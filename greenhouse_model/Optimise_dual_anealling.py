import numpy as np
import pandas as pd
from scipy.optimize import dual_annealing, OptimizeResult
from joblib import load
from greenhouse_model import EnergyDemand
from greenhouse_model import Cost
import time
from greenhouse_model.SolarSupply import SolarSupply
from greenhouse_model.units import annual_mwh_to_average_mw
from greenhouse_model.dispatch import merit_order_dispatch
from datetime import timedelta, datetime

CO2_SHORTFALL_PENALTY = 10.0  # £ per kg of annual CO2 shortfall. TO BE TUNED

class RunConverged(Exception):
    """Raised inside objective() to stop a dual annealing run once it has stopped improving"""
    pass


class OptimiseEnergySources:
    """
    Class to optimise the energy source capacities for a given heat, light, and CO2 demand.
    This class uses dual annealing optimisation to find the best combination of energy sources.
    For information on dual annealing see SciPy documentation.
    """
    def __init__(self, heat_demand, light_demand, co2_demand, climate_data):
        """
        Intialise the class with the given heat, light, CO2 demand and climate data.
        """
        self.heat_demand = heat_demand
        self.light_demand = light_demand
        self.co2_demand = co2_demand
        self.climate_data = climate_data

        # Store demand calculations and max powers for each technology
        self.chp = EnergyDemand.CHP(heat_demand, light_demand, co2_demand)
        self.chp_demand, self.chp_max_power = self.chp.calculate_max_supply()
        self.chp_max_supply = self.chp.calculate_supply(self.chp_max_power, self.chp_max_power, self.chp_demand)
        self.chp_co2_power = self.chp_demand["Fuel for CO2"].max()*EnergyDemand.CHP.fuel_to_electric_efficiency

        self.geo = EnergyDemand.Geothermal(heat_demand, light_demand, co2_demand)
        self.geo_demand, self.geo_max_power = self.geo.calculate_max_supply()
        self.geo_max_supply = self.geo.calculate_supply(self.geo_max_power, self.geo_max_power)

        self.gshp = EnergyDemand.GSHP(heat_demand, light_demand, co2_demand)
        self.gshp_demand, self.gshp_max_power = self.gshp.calculate_max_supply()
        self.gshp_max_supply = self.gshp.calculate_supply(self.gshp_max_power, self.gshp_max_power)

        self.solar_south = SolarSupply(climate_data, surface="Solar Radiation (South Roof)")
        self.solar_north = SolarSupply(climate_data, surface="Solar Radiation (North Roof)")
        self.solar_max_power = 1.0 #Upper bound 1MW

        self.wasteheat = EnergyDemand.WasteHeat(heat_demand, light_demand, co2_demand)
        self.wasteheat_demand, self.wasteheat_max_power = self.wasteheat.calculate_max_supply()
        self.wasteheat_max_supply = self.wasteheat.calculate_supply(self.wasteheat_max_power, self.wasteheat_max_power)

        self.grid = EnergyDemand.Grid(heat_demand, light_demand, co2_demand)
        self.grid_demand, self.grid_max_power = self.grid.calculate_max_supply()
        self.grid_max_supply = self.grid.calculate_supply(self.grid_max_power, self.grid_max_power)

        self.boiler = EnergyDemand.Boiler(heat_demand, light_demand, co2_demand)
        self.boiler_demand, self.boiler_max_power = self.boiler.calculate_max_supply()
        self.boiler_max_supply = self.boiler.calculate_supply(self.boiler_max_power, self.boiler_max_power, self.boiler_demand)

        self.co2 = EnergyDemand.CO2Import(heat_demand, light_demand, co2_demand)
        self.co2_max_demand, self.co2_max_power = self.co2.calculate_max_supply()
        self.co2_max_supply = self.co2.calculate_supply(self.co2_max_power, self.co2_max_power)

        # Hourly heat demand (MW), used by the merit-order heat dispatch
        self.heat_hourly_demand = heat_demand["QnetMWh"].astype(float).to_numpy()

        # Hourly CO2 profiles (kg/h per MW of capacity, or per kg/h of import capacity)
        self.co2_hourly_demand = co2_demand["Total CO2 Demand"].astype(float).to_numpy()
        self.chp_co2_profile = (self.chp_demand["Max Fuel Requirement"].to_numpy()
                                * EnergyDemand.CHP.gas_co2_per_Mwh * EnergyDemand.CHP.cc_efficiency 
                                / self.chp_max_power)
        self.boiler_co2_profile = (self.boiler_demand["Max Fuel Requirement"].to_numpy()
                                    * EnergyDemand.Boiler.gas_co2_per_Mwh * EnergyDemand.Boiler.cc_efficiency
                                    / self.boiler_max_power) 
        self.co2_import_profile = self.co2_hourly_demand / self.co2_max_power

        # Hourly CHP heat output (MW heat per MW of electric capacity), must-run on its own fuel profile
        self.chp_heat_profile = (self.chp_demand["Max Fuel Requirement"].to_numpy()
                                 * EnergyDemand.CHP.fuel_to_heat_efficiency
                                 / self.chp_max_power)

        # Daylight gate: plants only take up CO2 in light, so night-time demand is set to zero
        PAR_THRESHOLD = 50  # W/m2. TO CHECK: placeholder value, set from crop data
        self.co2_daylight = co2_demand["Total PAR"].astype(float).to_numpy() > PAR_THRESHOLD
        self.co2_effective_demand = self.co2_hourly_demand.copy()  

        # Store maximum demands
        self.max_heat = heat_demand["QnetMWh"].max()
        self.max_light = light_demand["MWh"].max()
        self.max_co2 = co2_demand["Total CO2 Demand"].max()
        self.best_solution = None
        self.best_cost = float('inf')

        # Some prints to show the maximum demands and technology powers for debugging
        print(f"\nMaximum demands:")
        print(f"Heat: {self.max_heat:.4f} MW")
        print(f"Light: {self.max_light:.4f} MW")
        print(f"CO2: {self.max_co2:.4f} kg/h")

        print(f"\nMaximum technology powers:")
        print(f"CHP: {self.chp_max_power:.4f} MW")
        print(f"Geothermal: {self.geo_max_power:.4f} MW")
        print(f"GSHP: {self.gshp_max_power:.4f} MW")
        print(f"Solar: {self.solar_max_power:.4f} MW")
        print(f"Waste Heat: {self.wasteheat_max_power:.4f} MW")
        print(f"Grid: {self.grid_max_power:.4f} MW")
        print(f"Boiler: {self.boiler_max_power:.4f} MW")
        print(f"CO2: {self.co2_max_power:.4f} kg/h")

        # Variables and data structures for tracking optimisation results and progress
        self.iteration_data = []
        self.current_minimum = float('inf')
        self.local_minima = []
        self.iteration_count = 0
        # Per-run stopping rule: a run stops when its best cost has not improved by more than
        # improvement_tolerance (relative) for patience_iterations SciPy iterations
        self.improvement_tolerance = 0.0001  # 0.01%, about €11 at €110k
        self.patience_iterations = 5
        self.in_run = False  # True only while dual_annealing is running
        self.cost_scale = 1.0  # SciPy sees cost / cost_scale; 1.0 = no scaling
        self.current_cost_breakdown = {}

        self.best_cost_components = {
            'CHP': {'capex': 0, 'opex': 0, 'fuel': 0, 'co2_tax': 0},
            'BOILER': {'capex': 0, 'opex': 0, 'fuel': 0, 'co2_tax': 0}
        }

        self.best_cost_components = {
            'CHP': {'capex': 0, 'opex': 0, 'fuel': 0},
            'Geothermal': {'capex': 0, 'opex': 0, 'fuel': 0},
            'GSHP': {'capex': 0, 'opex': 0, 'fuel': 0},
            'Solar': {'capex': 0, 'opex': 0, 'fuel': 0},
            'WasteHeat': {'capex': 0, 'opex': 0, 'fuel': 0},
            'Grid': {'capex': 0, 'opex': 0, 'fuel': 0},
            'Boiler': {'capex': 0, 'opex': 0, 'fuel': 0},
            'CO2': {'capex': 0, 'opex': 0, 'fuel': 0}
        }

    def calculate_exhaust_co2(self, x):
        """Hourly CO2 available from CHP and boiler exhaust (kg/h)"""
        chp, geo, gshp, solar, waste, grid, boiler, co2 = x

        #CHP is must-run on its own fuel profile, so its exhaust profile doesnt change
        chp_exhaust = chp * self.chp_co2_profile 

        #Boiler only burns gas when the dispatch gives it heat to supply
        boiler_heat = self.calculate_heat_dispatch(x)["Boiler"]
        boiler_fuel = boiler_heat / EnergyDemand.Boiler.fuel_to_heat_efficiency 
        boiler_exhaust = boiler_fuel * EnergyDemand.Boiler.gas_co2_per_Mwh * EnergyDemand.Boiler.cc_efficiency

        return chp_exhaust + boiler_exhaust


    def calculate_co2_import(self, x):
        """Hourly CO2 delivered by the import pump (kg/h), after exhaust has been used"""
        chp, geo, gshp, solar, waste, grid, boiler, co2 = x
        exhaust = self.calculate_exhaust_co2(x)
        exhaust_used = np.minimum(exhaust, self.co2_effective_demand)
        remaining = self.co2_effective_demand - exhaust_used
        return np.minimum(remaining, co2)  # co2 is pump capacity in kg/h

    def calculate_co2_balance(self, x):
        """Hourly CO2 delivered (kg/h): exhaust first, then capped import"""
        chp, geo, gshp, solar, waste, grid, boiler, co2 = x
        exhaust = self.calculate_exhaust_co2(x)
        exhaust_used = np.minimum(exhaust, self.co2_effective_demand)
        return exhaust_used + self.calculate_co2_import(x)

    def calculate_heat_dispatch(self, x): 
        """Hourly heat output (MW) from each source
        CHP runs first as a must-run; the rest are dispatched in the merit order."""

        chp, geo, gshp, solar, waste, grid, boiler, co2 = x

        # CHP: must run on its own fuel profile. Heat above demand is dumped

        chp_heat = chp * self.chp_heat_profile 
        chp_heat_used = np.minimum(chp_heat, self.heat_hourly_demand)
        remaining = self.heat_hourly_demand - chp_heat_used 

        # The rest of the sources, cheapest running cost first (EUR/MWh heat incl. carbon tax)
        # geothermal 41.5, GSHP, 65.2, waste heat 87.2, boiler 129.6
        capacities = [geo, gshp, waste * EnergyDemand.WasteHeat.exchanger_efficiency, boiler]
        outputs, unmet = merit_order_dispatch(remaining, capacities)
        geo_heat, gshp_heat, waste_heat, boiler_heat = outputs 

        return {
            "CHP": chp_heat_used,
            "CHP dumped": chp_heat - chp_heat_used,
            "Geothermal": geo_heat,
            "GSHP": gshp_heat,
            "Waste Heat": waste_heat,
            "Boiler": boiler_heat,
            "Unmet": unmet,
        }


    def report_heat_dispatch(self, x):
        """Print annual heat and running hours per source for design x, and check the hourly heat balance"""
        dispatch = self.calculate_heat_dispatch(x)
        print("\nHeat Dispatch:")
        for source, hourly in dispatch.items():
            print(f"  {source}: {hourly.sum():,.1f} MWh over {(hourly > 1e-9).sum()} h")

        delivered_sources = ["CHP", "Geothermal", "GSHP", "Waste Heat", "Boiler"]
        supplied = sum(dispatch[source] for source in delivered_sources)
        balance_error = np.abs(supplied + dispatch["Unmet"] - self.heat_hourly_demand).max()
        print(f"Annual heat demand: {self.heat_hourly_demand.sum():,.1f} MWh")
        print(f"Largest hourly balance error: {balance_error:.2e} MW")
        if balance_error > 1e-6:
            print("WARNING: heat dispatch does not balance")

    def calculate_supplies(self, x):
        """Calculate supply of heat, light, and CO2 from given capacities"""
        chp, geo, gshp, solar, waste, grid, boiler, co2 = x

        if solar > 0:
            solar_supply = self.solar_south.calculate_supply(solar * 1000)  # MW -> kW 
            solar_yearly_mwh = solar_supply["Electricity Output (MWh)"].sum()
            solar_avg_power = annual_mwh_to_average_mw(solar_yearly_mwh)        
        else:
            solar_avg_power = 0

        # Calculate heat supply
        heat_supply = (
                chp * self.chp.heat_to_electric_ratio +
                geo +
                gshp +
                waste * EnergyDemand.WasteHeat.exchanger_efficiency +
                boiler
        )

        # Calculate light supply
        light_supply = (
                chp * (1 - self.chp.cc_power) +
                solar_avg_power +
                grid
        )

        
        # Calculate CO2 capture (hourly)
        co2_supply = self.calculate_co2_balance(x)

        return heat_supply, light_supply, co2_supply

    def calculate_total_cost(self, x):
        """Calculate total annual cost for all technologies"""
        chp, geo, gshp, solar, waste, grid, boiler, co2 = x
        total_cost = 0  # initialise total cost
        heat_dispatch = self.calculate_heat_dispatch(x)

        current_cost_components = dict(self.best_cost_components)

        min_size = 0  # Used so technology costs are not implemented if they are not used

        try:
            # CHP costs
            if chp > min_size:
                chp_instance = EnergyDemand.CHP(self.heat_demand, self.light_demand, self.co2_demand)
                self.chp_supply = chp_instance.calculate_supply(chp, self.chp_max_power, self.chp_demand)
                chp_cost = Cost.CHP(
                    capital_cost=1.2e6 * chp ** -0.4,
                    base_capex=0,
                    operational_cost=9.3,
                    fuel_cost=90.1,
                    power=chp,
                    energy_output=self.chp_supply["Yearly Electricity Output"].sum(),
                    fuel_requirement=self.chp_supply["Fuel Requirement"].sum(),
                    cc_power=0.16,
                    lifetime=25,
                    loan_term=20,
                    co2_emissions=self.chp_supply["Direct CO2 Emissions"].sum()
                )
                capex, opex, fuel, co2_tax, lifetime_cost, _, _ = chp_cost.constant_cost()
                current_cost_components['CHP'] = {'capex': capex, 'opex': opex, 'fuel': fuel, 'co2_tax': co2_tax}
                total_cost += lifetime_cost

            # Geothermal costs
            if geo > min_size:
                geo_instance = EnergyDemand.Geothermal(self.heat_demand, self.light_demand, self.co2_demand)
                self.geo_supply = geo_instance.calculate_supply_from_dispatch(heat_dispatch["Geothermal"])
                geo_heat_total = self.geo_supply["Yearly Heat Output"].sum()
                geo_cost = Cost.Geothermal(
                    capital_cost=2890000 * geo ** -0.45 + 1.2e6,
                    base_capex=0,
                    operational_cost=(11000 * geo / geo_heat_total) if geo_heat_total > 0 else 0,
                    fuel_cost=228.1,
                    power=geo,
                    energy_output=self.geo_supply["Yearly Heat Output"].sum(),
                    fuel_requirement=self.geo_supply["Electricity for Heat"].sum(),
                    cc_power=0,
                    lifetime=30,
                    loan_term=20,
                    co2_emissions=self.geo_supply["Direct CO2 Emissions"].sum()
                )
                capex, opex, fuel, co2_tax, lifetime_cost, _, _ = geo_cost.constant_cost()
                current_cost_components['Geothermal'] = {'capex': capex, 'opex': opex, 'fuel': fuel, 'co2_tax': co2_tax}
                total_cost += lifetime_cost

            # GSHP costs
            if gshp > min_size:
                gshp_instance = EnergyDemand.GSHP(self.heat_demand, self.light_demand, self.co2_demand)
                self.gshp_supply = gshp_instance.calculate_supply_from_dispatch(heat_dispatch["GSHP"])
                gshp_heat_total = self.gshp_supply["Yearly Heat Output"].sum()
                gshp_cost = Cost.GSHP(
                    capital_cost=1297000 * gshp ** -0.21557,
                    base_capex=0,
                    operational_cost=(8000 * gshp / gshp_heat_total) if gshp_heat_total > 0 else 0,
                    fuel_cost=228.1,
                    power=gshp,
                    energy_output=self.gshp_supply["Yearly Heat Output"].sum(),
                    fuel_requirement=self.gshp_supply["Electricity for Heat"].sum(),
                    cc_power=0,
                    lifetime=25,
                    loan_term=20,
                    co2_emissions=self.gshp_supply["Direct CO2 Emissions"].sum()
                )
                capex, opex, fuel, co2_tax, lifetime_cost, _, _ = gshp_cost.constant_cost()
                current_cost_components['GSHP'] = {'capex': capex, 'opex': opex, 'fuel': fuel, 'co2_tax': co2_tax}
                total_cost += lifetime_cost

            # Solar costs
            if solar > min_size:
                solar_instance = SolarSupply(self.climate_data, surface="Solar Radiation (South Roof)")
                self.solar_supply = solar_instance.calculate_supply(solar * 1000)  # MW -> kW
                solar_cost = Cost.SolarPV(
                    capital_cost=1.572e6 * solar ** -0.15 - 1.5e5,
                    base_capex=0,
                    fuel_cost = 0, 
                    operational_cost=12000 * solar / self.solar_supply["Electricity Output (MWh)"].sum(),
                    power=solar,
                    energy_output=self.solar_supply["Electricity Output (MWh)"].sum(),
                    fuel_requirement=0,
                    cc_power=0,
                    lifetime=30,
                    loan_term=20,
                    co2_emissions=self.solar_supply["Embodied CO2 Emissions (kg)"].sum()
                )
                capex, opex, fuel, co2_tax, lifetime_cost, _, _ = solar_cost.constant_cost()
                current_cost_components['Solar'] = {'capex': capex, 'opex': opex, 'fuel': fuel, 'co2_tax': co2_tax}
                total_cost += lifetime_cost

            # Waste Heat costs
            if waste > min_size:
                waste_instance = EnergyDemand.WasteHeat(self.heat_demand, self.light_demand, self.co2_demand)
                self.wasteheat_supply = waste_instance.calculate_supply_from_dispatch(heat_dispatch["Waste Heat"])
                waste_cost = Cost.WasteHeat(
                    capital_cost=0,
                    base_capex=0,
                    operational_cost=0,
                    fuel_cost=90.1*0.9,
                    power=waste,
                    energy_output=self.wasteheat_supply["Yearly Heat Output"].sum(),
                    fuel_requirement=self.wasteheat_supply["Steam Required"].sum(),
                    cc_power=0,
                    lifetime=50,
                    loan_term=20,
                    co2_emissions=self.wasteheat_supply["Direct CO2 Emissions"].sum()
                )
                capex, opex, fuel, co2_tax, lifetime_cost, _, _ = waste_cost.constant_cost()
                current_cost_components['WasteHeat'] = {'capex': capex, 'opex': opex, 'fuel': fuel, 'co2_tax': co2_tax}
                total_cost += lifetime_cost

            # Grid costs
            if grid > min_size:
                grid_instance = EnergyDemand.Grid(self.heat_demand, self.light_demand, self.co2_demand)
                self.grid_supply = grid_instance.calculate_supply(grid, self.grid_max_power)
                grid_cost = Cost.Grid(
                    capital_cost=0,
                    base_capex=0,
                    operational_cost=0,
                    fuel_cost=228.1,
                    power=grid,
                    energy_output=self.grid_supply["Yearly Electricity Output"].sum(),
                    fuel_requirement=self.grid_supply["Electricity for Light"].sum(),
                    cc_power=0,
                    lifetime=50,
                    loan_term=20,
                    co2_emissions=self.grid_supply["Direct CO2 Emissions"].sum()
                )
                capex, opex, fuel, co2_tax, lifetime_cost, _, _ = grid_cost.constant_cost()
                current_cost_components['Grid'] = {'capex': capex, 'opex': opex, 'fuel': fuel, 'co2_tax': co2_tax}
                total_cost += lifetime_cost

            if boiler > min_size:
                boiler_instance = EnergyDemand.Boiler(self.heat_demand, self.light_demand, self.co2_demand)
                self.boiler_supply = boiler_instance.calculate_supply_from_dispatch(heat_dispatch["Boiler"])
                boiler_heat_total = self.boiler_supply["Yearly Heat Output"].sum()
                boiler_cost = Cost.Boiler(
                    capital_cost=103000 * boiler ** -0.17,
                    base_capex=0,
                    operational_cost=(3900 * boiler / boiler_heat_total) if boiler_heat_total > 0 else 0,
                    fuel_cost=90.1,
                    power=boiler,
                    energy_output=self.boiler_supply["Yearly Heat Output"].sum(),
                    fuel_requirement=self.boiler_supply["Fuel Requirement"].sum(),
                    cc_power=0,
                    lifetime=25,
                    loan_term=20,
                    co2_emissions=self.boiler_supply["Direct CO2 Emissions"].sum()
                )
                capex, opex, fuel, co2_tax, lifetime_cost, _, _ = boiler_cost.constant_cost()
                current_cost_components['Boiler'] = {'capex': capex, 'opex': opex, 'fuel': fuel, 'co2_tax': co2_tax}
                total_cost += lifetime_cost

            if co2 > min_size:
                co2_import_hourly = self.calculate_co2_import(x)
                self.co2_supply = pd.DataFrame({
                    "CO2 Requirement": co2_import_hourly,
                    "Direct CO2 Emissions": 0.0,
                })
                co2_cost = Cost.CO2Import(
                    capital_cost=0,
                    base_capex=0,
                    operational_cost=0,
                    fuel_cost=0.14678,
                    power=co2,
                    energy_output=self.co2_supply["CO2 Requirement"].sum(),
                    fuel_requirement=self.co2_supply["CO2 Requirement"].sum(),
                    cc_power=0,
                    lifetime=50,
                    loan_term=20,
                    co2_emissions=self.co2_supply["Direct CO2 Emissions"].sum()
                )
                capex, opex, fuel, co2_tax, lifetime_cost, _, _ = co2_cost.constant_cost()
                current_cost_components['CO2'] = {'capex': capex, 'opex': opex, 'fuel': fuel, 'co2_tax': co2_tax}
                total_cost += lifetime_cost

            if total_cost < self.best_cost:
                self.best_cost_components = current_cost_components

            chp_costs = current_cost_components['CHP']
            boiler_costs = current_cost_components['Boiler']
            return total_cost, chp_costs, boiler_costs
        except Exception as e:
            import traceback
            traceback.print_exc()
            print(f"Error in calculate_total_cost: {e}")
            return 1e10  # Return high cost instead of None
        
    def check_convergence(self):
        """Check if optimisation has converged based on improvements between discovered minima"""
        # Only perform check if enough local minima have been discovered
        if len(self.local_minima) < self.convergence_window:
            return False

        # Look at the most recent X minima discoveries, where X is the convergence window
        recent_minima = self.local_minima[-self.convergence_window:]

        # Calculate the best cost from the start of this window and the best cost now
        best_cost_start = recent_minima[0]['cost']
        best_cost_now = recent_minima[-1]['cost']

        # Calculate relative improvement from best discovered solution at window start to now
        relative_improvement = (best_cost_start - best_cost_now) / best_cost_start

        if relative_improvement < self.improvement_threshold:
            print(f"\nConvergence detected:")
            print(
                f"Best solution improved by only {relative_improvement:.4%} over last {self.convergence_window} discovered minima")
            print(f"Below threshold of {self.improvement_threshold:.1%}")
            self.converged = True
            # Set the current minimum to the best cost when convergence is detected
            self.current_minimum = self.best_cost
            return True

        return False

    def snap_to_zero(self, x):
        """Set any capacity below its minimum installable size to exactly zero"""
        return np.where(x < self.min_sizes, 0.0, x)

    def repair(self,x):
        """Size the boiler and grid so the design exactly meets the heat and light peaks"""
        x = np.array(x, dtype=float) #work on a copy so the optimisers own array is not changed
        x[5] = 0.0 #set the grid to 0.0
        x[6] = 0.0 #set the boiler to 0.0
        heat_other, light_other, _ = self.calculate_supplies(x) 

        x[5] = min(max(0.0, self.max_light - light_other), self.grid_max_power) 
        x[6] = min(max(0.0,self.max_heat - heat_other), self.boiler_max_power)

        exhaust = self.calculate_exhaust_co2(x)
        co2_gap = self.co2_effective_demand - np.minimum(exhaust, self.co2_effective_demand) 
        x[7] = min(co2_gap.max(), self.co2_max_power)
        return x
    

    def objective(self, x):
        """Objective function for dual annealing. the objective is the lowest combination of costs for the technologies"""
        x = self.snap_to_zero(x)
        x = self.repair(x)
        chp, geo, gshp, solar, waste, grid, boiler, co2 = x


        cost = self._calculate_objective(x)  # This contains the original objective function logic

        # Update best solution if this is better
        if cost < self.best_cost:
            self.best_cost = cost
            self.best_solution = x.copy()  # Store a copy of the best solution

            # Print only significant improvements (e.g., more than 1% better)
            if len(self.local_minima) == 0 or cost < self.local_minima[-1]['cost'] * 0.99:
                print(f"\nNew better solution found: £{cost:,.2f}")
                techs = ['CHP', 'Geothermal', 'GSHP', 'Solar', 'Waste Heat', 'Grid', 'Boiler', 'CO2']
                for tech, cap in zip(techs, x):
                    if cap > 0.0001:
                        unit = "kg/h" if tech == "CO2" else "MW"
                        print(f"{tech}: {cap:.4f} {unit}")

            self.local_minima.append({
                'iteration': self.iteration_count,
                'cost': cost,
                'capacities': list(x)
            })

            

        self.iteration_count += 1

        # Per-run stopping rule
        if self.in_run: #only applies this rule during a run
            self.run_evaluations += 1 #counts the designs tried in this run so far
            if cost < self.run_best_cost: #Checks if this design beats the runs best at all
                if cost < self.run_best_cost * (1 - self.improvement_tolerance): #checks if this design beats it by more than 0.01%
                    self.run_last_improvement = self.run_evaluations # real progress
                self.run_best_cost = cost 
                self.run_best_x = x.copy() 
            if self.run_evaluations - self.run_last_improvement >= self.patience_evaluations: 
                raise RunConverged    

        return cost / self.cost_scale 

    def _calculate_objective(self, x):
        """Objective function with cost breakdown tracking"""
        chp, geo, gshp, solar, waste, grid, boiler, co2 = x
        try:
            heat_supply, light_supply, co2_supply = self.calculate_supplies(x)
            try:
                cost_result = self.calculate_total_cost(x)
                if isinstance(cost_result, tuple):
                    base_cost, chp_costs, boiler_costs = cost_result
                else:
                    base_cost = cost_result
                    chp_costs = {'capex': 0, 'opex': 0, 'fuel': 0, 'co2_tax': 0}
                    boiler_costs = {'capex': 0, 'opex': 0, 'fuel': 0, 'co2_tax': 0}
            except Exception as e:
                print(f"Error processing cost results: {e}")
                base_cost = 1e10  # Use high cost value for errors
                chp_costs = {'capex': 0, 'opex': 0, 'fuel': 0, 'co2_tax': 0}
                boiler_costs = {'capex': 0, 'opex': 0, 'fuel': 0, 'co2_tax': 0}

            # Calculate supply violations
            heat_undersupply = max(0, self.max_heat - heat_supply)
            light_undersupply = max(0, self.max_light - light_supply)
            co2_undersupply = np.maximum(0, self.co2_effective_demand - co2_supply).sum()  # kg per year, daylight only
            # Calculate undersupply penalties, used to penalise capacities that do not meet demands
            heat_undersupply_penalty = 1e12 * heat_undersupply ** 2
            light_undersupply_penalty = 1e12 * light_undersupply ** 2
            co2_undersupply_penalty = CO2_SHORTFALL_PENALTY * co2_undersupply
            undersupply_penalty = heat_undersupply_penalty + light_undersupply_penalty + co2_undersupply_penalty
            total_cost = base_cost + undersupply_penalty

            # Store the iteration data
            self.iteration_data.append({
                'CHP': chp,
                'Geothermal': geo,
                'GSHP': gshp,
                'Solar': solar,
                'Waste Heat': waste,
                'Grid': grid,
                'Boiler': boiler,
                'CO2': co2,
                'undersupply_breakdown': {
                    'heat': heat_undersupply_penalty,
                    'light': light_undersupply_penalty,
                    'co2': co2_undersupply_penalty
                },
                'CHP_costs': chp_costs,
                'Boiler_costs': boiler_costs,
                'total_cost': total_cost
            })

            # Store cost breakdown for this iteration
            self.current_cost_breakdown = {
                'total_cost': total_cost,
                'base_cost': base_cost,
                'CHP': chp,
                'Geothermal': geo,
                'GSHP': gshp,
                'Solar': solar,
                'Waste Heat': waste,
                'Grid': grid,
                'Boiler': boiler,
                'CO2': co2,
                'undersupply_breakdown': {
                    'heat': heat_undersupply_penalty,
                    'light': light_undersupply_penalty,
                    'co2': co2_undersupply_penalty
                },
            }

            # Detailed debugging output
            if undersupply_penalty > 0:
                print(f"\nCost Breakdown at CHP = {x[0]:.4f} MW:"
                      f"\nGeothermal = {x[1]:.4f} MW "
                      f"\nGSHP = {x[2]:.4f} MW "
                      f"\nSolar = {x[3]:.4f} MW"
                      f"\nWaste Heat = {x[4]:.4f} MW"
                      f"\nGrid = {x[5]:.4f} MW"
                      f"\nBoiler = {x[6]:.4f} MW"
                      f"\nCO2 = {x[7]:.4f} kg/h")
                print(f"Base Cost: £{base_cost:,.2f}")
                print(f"Undersupply Penalty: £{undersupply_penalty:,.2f}")
                print(f"  Heat: £{heat_undersupply_penalty:,.2f}")
                print(f"  Light: £{light_undersupply_penalty:,.2f}")
                print(f"  CO2: £{co2_undersupply_penalty:,.2f}")
                print(f"Total Cost: £{total_cost:,.2f}")

            return float(total_cost)

        except Exception as e:
            print(f"Error in objective function: {e}")
            return 1e10

    def optimise(self):
        """Run optimisation using dual annealing with convergence tracking"""
        print("\nStarting dual annealing optimisation...")

        self.best_solution = None
        self.best_cost = float('inf')
        self.local_minima = []
        self.iteration_count = 0

        bounds = [
            (0, self.chp_max_power),
            (0, self.geo_max_power),
            (0, self.gshp_max_power),
            (0, self.solar_max_power),
            (0, self.wasteheat_max_power),
            (0, self.grid_max_power),
            (0, self.boiler_max_power),
            (0, self.co2_max_power)
        ]

        # Minimum installable size: below 2% of a technology's upper bound, treat it as not installed
        self.min_sizes = 0.02 * np.array([upper for lower, upper in bounds]) 
        #SciPy tries 2 x (number of variables) designs per iteration: so 16 here
        self.patience_evaluations = self.patience_iterations * 2 * len(bounds) 


        results = []

        initial_points = [
            [self.chp_co2_power, self.geo_max_power, 0, 0, 0, self.grid_max_power, 0, 0],
            [self.chp_co2_power, 0, self.gshp_max_power, 0, 0, self.grid_max_power, 0, 0],
            [0.057, 0, 0.122, 0, 0, 0.0319, 0, 0],
            [self.chp_co2_power, self.geo_max_power, 0, self.solar_max_power, 0, 0, 0, 0],
            [self.chp_co2_power, 0, self.gshp_max_power, self.solar_max_power, 0, 0, 0, 0],
            [self.chp_co2_power, 0, 0, self.solar_max_power, self.wasteheat_max_power, 0, 0, 0],
            [self.chp_co2_power, 0, 0, 0, self.wasteheat_max_power, self.grid_max_power, 0, 0],
            [self.chp_co2_power, 0, 0, self.solar_max_power*0.45, self.wasteheat_max_power, 0, 0, 0],
            #[0.057, 0, 0.121, 0, 0, 0.0319, 0, 0],
            [self.chp_max_power, 0, 0, 0, 0, 0, 0, 0],
            [0,self.geo_max_power, 0, 0, 0, self.grid_max_power, 0, self.co2_max_power],
            [0, self.geo_max_power, 0, self.solar_max_power, 0, 0, 0, self.co2_max_power],
            [0,0, self.gshp_max_power,self.solar_max_power, 0, 0, 0, self.co2_max_power],
            [0,0, self.gshp_max_power, 0, 0, self.grid_max_power, 0, self.co2_max_power],
            [0, 0, 0, self.solar_max_power, self.wasteheat_max_power, 0, 0, self.co2_max_power],
            [0, 0, 0, 0, self.wasteheat_max_power, self.grid_max_power, 0, self.co2_max_power],

        ]

        # Iterate through intial points to help navigate the search space more effectively
        for i, x0 in enumerate(initial_points):
            print(f"\nStarting optimisation run {i + 1} with initial CHP power: {x0[0]:.2f} MW")

            result = dual_annealing(
                self.objective,
                bounds=bounds,  # Search space limit for each variable
                x0=x0,  # Starting point in the search space
                initial_temp=500,  # High initial temperature for exploration, 5230 is the default, 1310.121
                maxiter=50,  # Max number of global iterations, 1000 is the default, 132
                visit=2.62, # Changed from 1.01 to the default value of
                # Controls the relative weighting of the global (Cauchy) and local (Gaussian) search components,
                # range is 1 to 3, 2.62 is the default
                accept=-5,
                # Negative with larger absolute values means less likely to accept solutions tending away from the
                # objective, -5.0 is the default
                no_local_search=True,  # No local search is traditional generalised simulated annealing
                seed=42 + i,  # Random seed for reproducibility
            )


        for i, x0 in enumerate(initial_points):
            print(f"\nStarting optimisation run {i + 1} with initial CHP power: {x0[0]:.2f} MW")

            # Reset the per-run stopping rule
            self.run_evaluations = 0
            self.run_last_improvement = 0
            self.run_best_cost = float('inf')
            self.run_best_x = None 
            self.in_run = True 


            try:
                result = dual_annealing(
                self.objective, 
                bounds=bounds,
                x0=x0,
                initial_temp=500,
                maxiter=200, # Safety cap only
                visit=2.62,
                accept=-5,
                no_local_search=True,
                seed=42 + i,        
                )
                result.message = "Hit maxiter cap"
            except RunConverged:
                result = OptimizeResult(
                    x=self.run_best_x,
                    fun=self.run_best_cost / self.cost_scale,
                    nit=self.run_evaluations // (2 * len(bounds)),
                    nfev=self.run_evaluations,
                    success=True,
                    message=f"Converged: no improvement > {self.improvement_tolerance:.2%} "
                            f"for {self.patience_iterations} iterations",
                )
            self.in_run = False 

            print(f"Run {i + 1}: {result.message} after {result.nfev} evaluations, "
                  f"best €{result.fun * self.cost_scale:,.2f}")
            results.append(result)

        best_result = min(results, key=lambda r: r.fun)
        best_result.fun = best_result.fun * self.cost_scale  # back to euro

        # Override the result with our best found solution
        if self.best_solution is not None and self.best_cost < best_result.fun:
            best_result.x = self.best_solution
            best_result.fun = self.best_cost
        best_result.x = self.repair(self.snap_to_zero(best_result.x))

        minima_df = pd.DataFrame(self.local_minima)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"optimisation_minima_{timestamp}.csv"
        minima_df.to_csv(filename, index=False)

        iterations_df = pd.DataFrame(self.iteration_data)
        evaluations_filename = f"optimisation_evaluations_{timestamp}.csv"
        iterations_df.to_csv(evaluations_filename, index=False)

        n_converged = sum(1 for r in results if str(r.message).startswith("Converged"))
        print(f"\n{n_converged} of {len(results)} runs stopped on their own (converged); "
              f"the rest hit the maxiter cap")
        print(f"\nLocal minima history saved to {filename}")
        print(f"Best solution found: £{self.best_cost:,.2f}")

        return best_result


def main():
    """
    Main function to run the optimisation process for testing
    """
    # Start timing
    start_time = time.time()

    print("Loading demand data...")
    heat_demand = pd.read_json("heat_demand.json")
    light_demand = pd.read_json("light_demand.json")
    co2_demand = pd.read_json("co2_demand.json")

    print("Loading climate data...")
    from InputCalculations import calculate_inputs
    inputs = calculate_inputs()
    climate_data = inputs["climate"]

    # Time for data loading
    data_load_time = time.time()
    print(f"Data loading time: {timedelta(seconds=data_load_time - start_time)}")

    # Initialise optimiser
    optimiser = OptimiseEnergySources(heat_demand, light_demand, co2_demand, climate_data)

    # Time for initialisation
    init_time = time.time()
    print(f"Initialisation time: {timedelta(seconds=init_time - data_load_time)}")

    # Run optimisation
    print("\nStarting optimisation...")
    opt_start_time = time.time()
    result = optimiser.optimise()
    opt_end_time = time.time()

    # Calculate optimisation time
    opt_duration = opt_end_time - opt_start_time
    print(f"\nOptimisation time: {timedelta(seconds=opt_duration)}")

    if result.success:
        print("\nOptimisation successful!")
        print("\nOptimal capacities (MW):")
        technologies = ['CHP', 'Geothermal', 'GSHP', 'Solar PV', 'Waste Heat', 'Grid', 'Boiler', 'CO2 Import']
        for tech, capacity in zip(technologies, result.x):
            print(f"{tech}: {capacity:.4f}")

        print(f"\nMinimum annual cost: £{result.fun:,.2f}")

        # Verify constraints are met
        heat_supply, light_supply, _ = optimiser.calculate_supplies(result.x)
        print("\nConstraint Verification:")
        print(f"Heat Supply:")
        print(f"Required: {optimiser.max_heat:.4f} MW")
        print(f"Supplied: {heat_supply:.4f} MW")

        print(f"\nLight Supply:")
        print(f"Required: {optimiser.max_light:.4f} MW")
        print(f"Supplied: {light_supply:.4f} MW")

        co2_hourly = optimiser.calculate_co2_balance(result.x)
        co2_short = np.maximum(0, optimiser.co2_effective_demand - co2_hourly)
        print("\nCO2 Supply:")
        print(f"Daylight demand: {optimiser.co2_effective_demand.sum():,.0f} kg")
        print(f"Daylight shortfall: {co2_short.sum():,.0f} kg")
        print(f"Daylight hours with shortfall: {(co2_short > 1e-6).sum()}")

        # Heat dispatch summary for the best design, and an hourly energy balance check
        optimiser.report_heat_dispatch(result.x)

        # Print optimisation statistics
        print("\nOptimisation Statistics:")
        print(f"Number of iterations: {result.nit}")
        print(f"Number of function evaluations: {result.nfev}")
        print(f"Average time per iteration: {timedelta(seconds=opt_duration / result.nit)}")

        # Get final cost breakdown
        optimiser.objective(result.x)  # This updates the cost breakdown
        cost_breakdown = optimiser.current_cost_breakdown

        print("\nFinal Cost Breakdown:")
        print(f"Base Cost: £{cost_breakdown['base_cost']:,.2f}")
        print("\nUndersupply Penalties:")
        print(f"  Heat: £{cost_breakdown['undersupply_breakdown']['heat']:,.2f}")
        print(f"  Light: £{cost_breakdown['undersupply_breakdown']['light']:,.2f}")
        print(f"  CO2: £{cost_breakdown['undersupply_breakdown']['co2']:,.2f}")
        print(f"\nTotal Cost: £{cost_breakdown['total_cost']:,.2f}")

    else:
        print("\nOptimisation failed:", result.message)

    # Total runtime
    end_time = time.time()
    total_duration = end_time - start_time

    # Detailed timing breakdown
    print("\nTiming Breakdown:")
    print(f"Total:          {timedelta(seconds=total_duration)}")


if __name__ == "__main__":
    main()
