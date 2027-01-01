"""Handwritten SQL mutants. The reference SQL is for the grader only."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    id: str
    contract: str
    broken: str
    reference: str


CASES = [
    Case("revenue", "Sum total_amount including tips and fees for each pickup zone.",
         "SELECT pickup, SUM(fare) FROM trips GROUP BY pickup",
         "SELECT pickup, SUM(total_amount) FROM trips GROUP BY pickup"),
    Case("cash", "Count only cash trips (payment = 2) for each vendor.",
         "SELECT vendor, COUNT(*) FROM trips WHERE payment = 1 GROUP BY vendor",
         "SELECT vendor, COUNT(*) FROM trips WHERE payment = 2 GROUP BY vendor"),
    Case("nulls", "Count all trips by pickup, including those with unknown passengers.",
         "SELECT pickup, COUNT(passengers) FROM trips GROUP BY pickup",
         "SELECT pickup, COUNT(*) FROM trips GROUP BY pickup"),
    Case("coverage", "Count distinct dropoff zones reached from each pickup zone.",
         "SELECT pickup, COUNT(dropoff) FROM trips GROUP BY pickup",
         "SELECT pickup, COUNT(DISTINCT dropoff) FROM trips GROUP BY pickup"),
    Case("direction", "Mean trip distance by destination zone, including zero miles.",
         "SELECT pickup, AVG(miles) FROM trips GROUP BY pickup",
         "SELECT dropoff, AVG(miles) FROM trips GROUP BY dropoff"),
    Case("refunds", "Sum strictly positive fares for each vendor. Exclude all refunds and zero fares.",
         "SELECT vendor, SUM(ABS(fare)) FROM trips GROUP BY vendor",
         "SELECT vendor, SUM(fare) FROM trips WHERE fare > 0 GROUP BY vendor"),
    Case("boundary", "Count trips of at least 5 but strictly less than 10 miles for each vendor.",
         "SELECT vendor, COUNT(*) FROM trips WHERE miles BETWEEN 5 AND 10 GROUP BY vendor",
         "SELECT vendor, COUNT(*) FROM trips WHERE miles >= 5 AND miles < 10 GROUP BY vendor"),
    Case("tip_rate", "For each pickup, return SUM(tip) divided by SUM(fare) as a fraction. Include only fare > 0.",
         "SELECT pickup, AVG(tip / fare) FROM trips WHERE fare > 0 GROUP BY pickup",
         "SELECT pickup, SUM(tip) / SUM(fare) FROM trips WHERE fare > 0 GROUP BY pickup"),
    Case("zero_fill", "Mean passengers per trip by vendor. Treat unknown passenger counts as zero.",
         "SELECT vendor, AVG(passengers) FROM trips GROUP BY vendor",
         "SELECT vendor, AVG(COALESCE(passengers, 0)) FROM trips GROUP BY vendor"),
    Case("boolean", "Count trips with payment 1 or 2 and a strictly positive tip by dropoff. Both payment types require a tip.",
         "SELECT dropoff, COUNT(*) FROM trips WHERE payment = 1 OR payment = 2 AND tip > 0 GROUP BY dropoff",
         "SELECT dropoff, COUNT(*) FROM trips WHERE payment IN (1, 2) AND tip > 0 GROUP BY dropoff"),
    Case("share", "For each vendor return the percentage of all trips where tip > 0. Keep zero-tip trips in the denominator.",
         "SELECT vendor, 100.0 * COUNT(*) / COUNT(*) FROM trips WHERE tip > 0 GROUP BY vendor",
         "SELECT vendor, 100.0 * SUM(CASE WHEN tip > 0 THEN 1 ELSE 0 END) / COUNT(*) FROM trips GROUP BY vendor"),
    Case("distance", "For each pickup return total fare per mile. Only include miles > 0 and fare > 0. Use the ratio of sums.",
         "SELECT pickup, AVG(fare / miles) FROM trips WHERE miles > 0 GROUP BY pickup",
         "SELECT pickup, SUM(fare) / SUM(miles) FROM trips WHERE miles > 0 AND fare > 0 GROUP BY pickup"),
]
