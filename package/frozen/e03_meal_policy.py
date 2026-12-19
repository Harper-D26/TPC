"""One-statement fix to the official RuleNeSy meal-state decision."""
from chinatravel.agent.nesy_agent.rule_driven_rec import RuleDrivenAgent
from chinatravel.agent.nesy_agent.utils import time_compare_if_earlier_equal, add_time_delta


class MealStateRuleDrivenAgent(RuleDrivenAgent):
    def select_next_poi_type(
        self,
        candidates_type,
        plan,
        poi_plan,
        current_day,
        current_time,
        current_position,
    ):

        if current_day == self.query["days"] - 1:
            if time_compare_if_earlier_equal(
                poi_plan["back_transport"]["BeginTime"],
                add_time_delta(current_time, 180),
            ):
                return "back-intercity-transport", ["back-intercity-transport"]

        haved_lunch_today, haved_dinner_today = (
            any(a.get("type") == "lunch" for a in plan[current_day]["activities"]),
            any(a.get("type") == "dinner" for a in plan[current_day]["activities"]),
        )
        candidates_type = ["attraction"]
        if (not haved_lunch_today) and time_compare_if_earlier_equal(
            current_time, "12:30"
        ):
            candidates_type.append("lunch")
        if (not haved_dinner_today) and time_compare_if_earlier_equal(
            current_time, "18:30"
        ):
            candidates_type.append("dinner")
        if "accommodation" in poi_plan and current_day < self.query["days"] - 1:
            candidates_type.append("hotel")

        hour, minuate = int(current_time.split(":")[0]), int(current_time.split(":")[1])

        # too late
        if (
            time_compare_if_earlier_equal("22:30", add_time_delta(current_time, 120))
            and "hotel" in candidates_type
        ):
            return "hotel", ["hotel"]

        # lunch time
        if ("lunch" in candidates_type) and (
            time_compare_if_earlier_equal("11:00", add_time_delta(current_time, 40))
            or time_compare_if_earlier_equal("12:40", add_time_delta(current_time, 120))
        ):
            return "lunch", ["lunch"]

        # dinner time
        if ("dinner" in candidates_type) and (
            time_compare_if_earlier_equal("17:00", add_time_delta(current_time, 40))
            or time_compare_if_earlier_equal("19:00", add_time_delta(current_time, 120))
        ):
            return "dinner", ["dinner"]

        return "attraction", candidates_type
        return "attraction", ["attraction"]
