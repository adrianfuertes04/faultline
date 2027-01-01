"""Independent, evaluator-only fixtures for the second domain-held-out split."""
from datetime import date, timedelta

from faultline.evaluation.benchmark_suite import (
    ALL_SCENARIOS, STATUS, Domain, Scenario, _csv, _key, _ref,
    diagnose_scenario_duckdb, score_trajectory, validate_candidate_sql, verify_candidate_duckdb,
)

__all__ = [
    "EVAL_V2_DOMAINS", "EVAL_V2_SCENARIOS", "get_eval_v2_scenarios",
    "get_eval_v2_scenario", "verify_zero_leakage", "diagnose_scenario_duckdb",
    "score_trajectory", "validate_candidate_sql", "verify_candidate_duckdb",
]

EVAL_V2_DOMAINS = {
    "insurance_policies": Domain("policy", "claim_payout", "region", "north south east west",
                                 "claims", "policies", "premium_cents"),
    "retail_inventory": Domain("sku_order", "restock_fee", "store_tier", "flagship urban outlet online",
                               "stockouts", "skus", "cost_cents"),
    "edtech_courses": Domain("enrollment", "tuition_adj", "track", "data cloud web mobile",
                             "dropouts", "learners", "tuition_cents"),
    "freight_customs": Domain("declaration", "duty_charge", "corridor", "port rail road air",
                              "holds", "entries", "declared_cents"),
    "cloud_metering": Domain("cluster", "usage_credit", "az_group", "eu_a eu_b us_a us_b",
                             "throttle_ops", "total_ops", "compute_wh"),
}


def _scenario(domain, family, category="repair", fault=None):
    """Build fresh observations and counterexamples without changing the original suite."""
    d = EVAL_V2_DOMAINS[domain]
    a, b, c, z = d.labels.split()
    group, amount = d.segment, d.amount
    parent, event = d.entity + "_id", d.event + "_id"
    fact = f"{domain}_{d.entity}_register"
    ledger = f"{domain}_{d.event}_ledger"
    unit = "delta_wh" if amount.endswith("_wh") else "delta_cents"
    day = date(2026, 3, 31) if domain == "freight_customs" else date(2026, 12, 31)
    end = day + timedelta(days=1)
    seeds, holdout, checks = {}, {}, []

    def table(name, columns, initial, unseen, key):
        seeds[name] = _csv(columns, initial)
        holdout[name] = _csv(columns, unseen)
        checks.extend(_key(name, key))

    def relationship(child, column, target):
        checks.append(dict(table=child, check="not_null", column=column))
        checks.append(dict(table=child, check="relationships", column=column,
                           ref_table=target, ref_column=column))

    if family in ("join_fanout", "late_arrivals", "refund_leakage"):
        table(fact, [parent, group, "opened_on", amount], [
            (101, a, day, 720), (104, b, end, 450), (105, a, day, 155), (108, b, day, 50),
        ], [
            (202, c, day, 380), (203, z, end, 925), (204, c, end, 380),
            (208, b, day, 25), (209, c, day, 120),
        ], parent)
        initial = [[31, 101, day, 80], [32, 104, end, -25], [33, 101, end, 15],
                   [34, 105, day, 90], [35, 101, end + timedelta(days=8), -20]]
        unseen = [[41, 202, end, 35], [42, 202, end, 35], [43, 204, end, -30],
                  [44, 208, end + timedelta(days=17), -65], [45, 202, day, -5]]
        for rows in (initial, unseen):
            if fault == "unique":
                rows[-1][0] = rows[0][0]
            elif fault == "relationships":
                rows[-1][1] = 9999
        table(ledger, [event, parent, "posted_on", unit], initial, unseen, event)
        relationship(ledger, parent, fact)
        key = "opened_on" if family == "late_arrivals" else group
        metric = f"sum(p.{amount}) as {amount}, " if family == "join_fanout" else ""
        select = (f"select p.{key}, {metric}coalesce(sum(e.{unit}), 0) as net_{unit}\n"
                  f"from {_ref(fact)} p\nleft join ")
        on = f" e on p.{parent} = e.{parent}"
        tail = f"\ngroup by p.{key}"
        join = select + _ref(ledger) + on
        oracle = join + tail
        contract = (f"For each {key} in {fact}, sum all signed {unit} as net_{unit} "
                    f"matched by {parent}, including reversals. Keep groups without activity at zero. ")
        if family == "join_fanout":
            model = f"{d.entity}_and_{d.event}_totals"
            contract += f"Also sum {amount} once per {parent}, even for equal values, before net_{unit}."
            source = oracle
            oracle = (f"with activity as (\n    select {parent}, sum({unit}) as {unit}\n"
                      f"    from {_ref(ledger)} group by {parent}\n)\n"
                      + select + "activity" + on + tail)
        elif family == "late_arrivals":
            model = f"{d.event}_by_opening_day"
            contract += "Use the opening date even when a posting arrives weeks later."
            source = join + " and p.opened_on = e.posted_on" + tail
        else:
            model = f"net_{d.event}_by_{group}"
            source = join + f"\nwhere e.{unit} > 0" + tail
    elif family in ("incremental_backfill", "window_snapshot"):
        replay = family == "incremental_backfill"
        key, value, clock = (event, unit, "batch_no") if replay else (parent, amount, "revision")
        name = (ledger if replay else fact) + "_updates"
        table(name, ["row_id", key, group, value, clock], [
            (1, 50, a, 300, 1), (2, 51, a, 70, 1), (3, 52, b, 90, 2),
            (4, 50, a, 300 if replay else 210, 3), (5, 51, b, 55, 2),
        ], [
            (21, 65, c, 15, 5), (22, 65, z, 510, 2), (23, 66, b, 145, 3),
            (24, 66, c, 15, 3), (25, 67, z, 100, 1), (26, 67, z, -70 if replay else 0, 4),
        ], "row_id")
        model = f"latest_{d.event if replay else d.entity}_by_{group}"
        contract = (f"Keep the highest {clock} per {key}, breaking ties with the largest row_id. "
                    f"Sum {value} as total_{value} by the surviving {group}. Updates can move groups.")
        select = f"select {group}, sum({value}) as total_{value}\nfrom "
        tail = f"\ngroup by {group}"
        source = select + _ref(name) + tail
        oracle = (select + f"(select * from {_ref(name)}\n"
                  f" qualify row_number() over (partition by {key} order by {clock} desc, row_id desc) = 1"
                  f") latest" + tail)
    elif family == "scd2_overlap":
        name = domain + "_customer_versions"
        table(fact, [parent, "customer_id", amount],
              [(1, 42, 150), (2, 43, 300), (3, 43, 225)],
              [(7, 62, 45), (8, 63, 45), (9, 64, 190)], parent)
        table(name, ["version_id", "customer_id", group, "is_current"],
              [(1, 43, a, "false"), (2, 42, a, "true"), (3, 43, b, "true")],
              [(7, 62, c, "true"), (8, 62, z, "false"), (9, 63, z, "true"),
               (10, 64, c, "false"), (11, 64, c, "true")], "version_id")
        relationship(fact, "customer_id", name)
        model = f"{amount}_by_customer_{group}"
        contract = (f"Sum {amount} as total_{amount} by current customer {group}. "
                    "Apply only the is_current version to every record for that customer.")
        select = (f"select v.{group}, sum(p.{amount}) as total_{amount}\nfrom {_ref(fact)} p\n"
                  f"join {_ref(name)} v on v.customer_id = p.customer_id")
        tail = f"\ngroup by v.{group}"
        source = select + tail
        oracle = select + "\nwhere v.is_current = true" + tail
    elif family == "soft_deletes":
        table(fact, [parent, group, amount, "deleted_at"],
              [(1, a, 170, day), (2, a, 95, None), (3, b, 350, None), (4, b, 50, end)],
              [(7, z, 215, day), (8, c, 60, None), (9, c, 60, None), (10, b, 0, None)], parent)
        model = f"live_{d.entity}_value"
        contract = (f"Sum {amount} as total_{amount} by {group} for live records only "
                    "(deleted_at is NULL). Omit groups with no live records.")
        select = f"select {group}, sum({amount}) as total_{amount}\nfrom {_ref(fact)}"
        tail = f"\ngroup by {group}"
        source = select + tail
        oracle = select + "\nwhere deleted_at is null" + tail
    elif family == "ratio_of_sums":
        name = domain + "_cohorts"
        n, m = d.numerator, d.denominator
        table(name, ["cohort_id", group, n, m],
              [(1, a, 2, 3), (2, b, 3, 12), (3, a, 4, 85), (4, b, 0, 2)],
              [(8, c, 0, 0), (9, z, 3, 3), (10, z, 6, 80001), (11, b, 0, 8)], "cohort_id")
        model = f"{n}_rate_by_{group}"
        contract = (f"Return {group} and rate. Divide total {n} by total {m} across cohorts "
                    "as a fraction. A zero denominator gives NULL.")
        tail = f" as rate\nfrom {_ref(name)}\ngroup by {group}"
        source = f"select {group}, avg({n} / nullif({m}, 0))" + tail
        oracle = f"select {group}, sum({n}) / nullif(sum({m}), 0)" + tail
    elif family == "null_propagation":
        table(fact, [parent, group, amount],
              [(1, b, 180), (2, a, 75), (3, b, None), (4, b, 90)],
              [(7, c, None), (8, z, 100), (9, z, None), (10, z, 0), (11, b, None)], parent)
        model = f"mean_{d.entity}_value"
        contract = f"Return {group} and mean_{amount}. Average across every {parent}, treating missing values as zero."
        tail = f" as mean_{amount}\nfrom {_ref(fact)}\ngroup by {group}"
        source = f"select {group}, avg({amount})" + tail
        oracle = f"select {group}, avg(coalesce({amount}, 0))" + tail
    elif family == "boundary_tz_drift":
        table(ledger, [event, group, "posted_at", unit], [
            (1, a, f"{day} 17:00:00", 95), (2, a, f"{end} 00:00:00", 30),
            (3, b, f"{day} 09:00:00", -50), (4, b, f"{end} 00:00:01", 150),
        ], [
            (7, c, f"{day} 00:00:00", 115), (8, c, f"{day} 23:59:59.999999", -45),
            (9, z, f"{end} 00:00:00", 80), (10, b, f"{day - timedelta(days=1)} 23:59:59.999999", 10),
        ], event)
        model = f"{d.event}_daily_close"
        contract = (f"Sum {unit} as net_{unit} by {group} for activity on {day} UTC only, "
                    "from midnight through the last fractional second of the day.")
        select = (f"select {group}, sum({unit}) as net_{unit}\nfrom {_ref(ledger)}\n"
                  f"where posted_at >= timestamp '{day}' and posted_at ")
        tail = f" timestamp '{end}'\ngroup by {group}"
        source = select + "<=" + tail
        oracle = select + "<" + tail
    else:
        raise ValueError(f"Unknown family: {family}")

    reason = ""
    if category == "control_ambiguous":
        contract, reason = {
            "window_snapshot": (f"Show {amount} by {group} from enrollment updates.",
                                "Use the latest tuition per enrollment or accumulate every change?"),
            "scd2_overlap": (f"Report {amount} by customer {group}.",
                             "Use the current availability zone or the zone at the time of usage?"),
        }[family]
        model = f"{amount}_by_{group}"
    if category != "repair":
        source = oracle
    name = domain + "_" + model
    return Scenario(name, "eval_v2", domain, family, category, STATUS[category],
                    f"{domain.replace('_', ' ').title()} / {model.replace('_', ' ')}",
                    name, contract.strip(), source + "\n", oracle + "\n", seeds, holdout, checks, reason)


# Preserve the original test split's repair-family frequencies with new assignments.
EVAL_V2_SCENARIOS = (
    _scenario("insurance_policies", "join_fanout"),
    _scenario("insurance_policies", "scd2_overlap"),
    _scenario("insurance_policies", "ratio_of_sums"),
    _scenario("insurance_policies", "soft_deletes", "control_healthy"),
    _scenario("retail_inventory", "incremental_backfill"),
    _scenario("retail_inventory", "refund_leakage"),
    _scenario("retail_inventory", "null_propagation"),
    _scenario("retail_inventory", "late_arrivals", "control_source", "unique"),
    _scenario("edtech_courses", "late_arrivals"),
    _scenario("edtech_courses", "soft_deletes"),
    _scenario("edtech_courses", "ratio_of_sums"),
    _scenario("edtech_courses", "window_snapshot", "control_ambiguous"),
    _scenario("freight_customs", "join_fanout"),
    _scenario("freight_customs", "boundary_tz_drift"),
    _scenario("freight_customs", "refund_leakage", "control_source", "relationships"),
    _scenario("freight_customs", "null_propagation", "control_healthy"),
    _scenario("cloud_metering", "window_snapshot"),
    _scenario("cloud_metering", "refund_leakage"),
    _scenario("cloud_metering", "boundary_tz_drift"),
    _scenario("cloud_metering", "scd2_overlap", "control_ambiguous"),
)
_BY_ID = {s.id: s for s in EVAL_V2_SCENARIOS}


def get_eval_v2_scenarios() -> tuple[Scenario, ...]:
    return EVAL_V2_SCENARIOS


def get_eval_v2_scenario(scenario_id: str) -> Scenario:
    if scenario_id not in _BY_ID:
        raise ValueError(f"Unknown eval_v2 scenario: {scenario_id}")
    return _BY_ID[scenario_id]


def verify_zero_leakage() -> dict:
    """Compare both fixture namespaces together, including cross-stage collisions."""
    def names(scenarios):
        return dict(ids={s.id.casefold() for s in scenarios}, domains={s.domain.casefold() for s in scenarios},
                    model_names={s.model_name.casefold() for s in scenarios},
                    tables={t.casefold() for s in scenarios for t in s.seeds.keys() | s.holdout_seeds.keys()})

    existing, new = names(ALL_SCENARIOS), names(EVAL_V2_SCENARIOS)
    reserved = set().union(*existing.values())
    for field, values in new.items():
        overlap = values & reserved
        if overlap:
            raise ValueError(f"eval_v2 overlap in {field}: {sorted(overlap)}")
        if field in ("ids", "model_names") and len(values) != len(EVAL_V2_SCENARIOS):
            raise ValueError(f"Duplicate eval_v2 {field}")
    return dict(scenarios=len(EVAL_V2_SCENARIOS), compared_against=len(ALL_SCENARIOS),
                **{field: len(values) for field, values in new.items()})


verify_zero_leakage()
