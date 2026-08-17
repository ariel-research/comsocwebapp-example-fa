"""A complete comsocwebapp application in a single file: fair item allocation.

Five housemates are giving up a shared flat and have to divide the furniture
and appliances between them.  Each one spreads 100 points over the items to say
what each is worth *to them*; a rule then hands every housemate a bundle, and
publishes the arithmetic that says the split was fair.

Run it::

    pip install -r requirements.txt
    python app.py

Then open http://127.0.0.1:5020/ and log in as admin@example.com / admin.

Settings come from two places.  What is not secret -- the port, the database
path, the folders -- is the CONFIG dict below, and is committed.  What is
secret -- the session key, any OAuth client secrets, a database password --
goes in a .env file next to this one, which .gitignore keeps out of the
repository; copy example.env to .env to fill it in.

The file is in four parts: configuration, the allocation rules, seeding, and
the entry point.
"""

import os
from comsocwebapp import adapters, auth, create_app, db, dummy, oauth, poll, rules


# --------------------------------------------------------------------------
# 1. Configuration -- how this application is set up
# --------------------------------------------------------------------------

# Load the .env file sitting next to this one into the environment, if there is
# one.  It holds the session key, the OAuth client secrets and the database
# password -- things that should not be on GitHub.  Copy example.env to .env to
# add yours.
import dotenv; dotenv.load_dotenv()

HERE = os.path.dirname(os.path.abspath(__file__))

#: How many points each housemate distributes over the items.  It is stored on
#: the poll as ``budget_limit`` -- the one numeric limit a poll carries, read
#: according to its type (poll.LIMIT_MEANING) -- so the ballot page enforces
#: "must total exactly 100" without this application doing anything.
POINT_LIMIT = 100

CONFIG = {
    "PORT": 5020,      # Port for the development server.
    "LANGUAGE": "en",  # GUI language: one of comsocwebapp.i18n.available_languages().

    "DATABASE_ENGINE": "sqlite",  # or postgresql / mysql / mariadb

    # SQLite wants only a path, kept next to the code:
    "DATABASE_FILE": os.path.join(HERE, "instance", "flat_division.sqlite"),

    # For a server engine, replace the DATABASE_FILE line above with these four:
    #   "DATABASE_HOST": "localhost",
    #   "DATABASE_PORT": 5432,
    #   "DATABASE_NAME": "flat_division",
    #   "DATABASE_USER": "division_app",
    # and add DATABASE_PASSWORD in .env.

    # Cookies ignore the port, so every app served from 127.0.0.1 shares a
    # cookie jar; a name of its own keeps this login separate from the others'.
    "SESSION_COOKIE_NAME": "fa_session",

    "TEMPLATE_FOLDER": os.path.join(HERE, "templates"),
    # Whatever we do not provide falls back to the copies inside comsocwebapp.
    # Set to None to use the package's templates only.

    "STATIC_FOLDER": os.path.join(HERE, "static"),
    # Our own CSS and images, served at /static.
    # Set to None to use the package's.
}


# --------------------------------------------------------------------------
# 2. The allocation rules
# --------------------------------------------------------------------------
# An allocation is only interesting next to the reason it is fair, so every
# rule this application offers ends its log with the same audit: what each
# housemate's own bundle is worth to them, what somebody else's bundle would
# have been worth, and which fairness guarantees survive.  Those log lines are
# what the housemates read on the results page, so the audit is the product
# here -- the bundles alone would be a verdict without a justification.
#
# Two definitions, both standard, both computed from the ballots as cast:
#
#   proportional  every agent values its own bundle at >= 1/n of what it
#                 values everything put together.
#   EF1           for every pair of agents, any envy the first feels towards
#                 the second disappears once one item is removed from the
#                 second's bundle ("envy-free up to one item").
#
# EF1 is the guarantee to expect: with indivisible items envy-freeness proper
# is often impossible -- one car and two heirs -- while round-robin reaches EF1
# on any valuations at all.

def _bundle_value(valuation: dict, bundle) -> int:
    """What one agent's valuation says a bundle of items is worth."""
    return sum(valuation.get(item, 0) for item in bundle)


def fairness_report(valuations: dict, bundles: dict, labels: dict) -> list[str]:
    """Audit an allocation and return the log lines describing it.

    ``valuations`` is ``{agent: {item: value}}`` -- exactly the shape
    :func:`adapters.preference_matrix` returns -- and ``bundles`` is
    ``{agent: [item, ...]}``, the shape every fairpyx algorithm returns.  So
    this works on the output of any rule below, ours or the library's.
    """
    agents = sorted(valuations)
    lines = ["", "Fairness audit (from the ballots as cast):"]
    if not agents:
        # Every guarantee below holds vacuously over nobody, which would print
        # a reassuring "envy-free" for an allocation that never happened.
        return lines + ["  Nobody has cast a ballot, so there is nothing to audit."]
    n = len(agents)

    envy_free = proportional_for_all = ef1 = True
    for agent in agents:
        valuation = valuations[agent]
        own = _bundle_value(valuation, bundles.get(agent, ()))
        everything = sum(valuation.values())
        share = everything / n

        # Envy: how much better somebody else's bundle looks from here.
        worst_envy, envied = 0, None
        for other in agents:
            if other == agent:
                continue
            other_bundle = bundles.get(other, ())
            envy = _bundle_value(valuation, other_bundle) - own
            if envy > worst_envy:
                worst_envy, envied = envy, other
            # EF1: drop the single item this agent values most in the other's
            # bundle, and the envy has to be gone.
            if other_bundle:
                best = max(valuation.get(item, 0) for item in other_bundle)
                if _bundle_value(valuation, other_bundle) - best > own:
                    ef1 = False

        is_proportional = own >= share
        proportional_for_all &= is_proportional
        if worst_envy > 0:
            envy_free = False

        lines.append(
            f"  {labels.get(agent, agent)}: own bundle worth {own}"
            f" (fair share {share:.1f} of {everything});"
            f" {'proportional' if is_proportional else 'BELOW its fair share'};"
            + (f" envies {labels.get(envied, envied)} by {worst_envy}."
               if envied is not None else " envies nobody.")
        )

    lines.append(
        "Verdict: "
        + ("envy-free" if envy_free else ("envy-free up to one item (EF1)"
                                          if ef1 else "not EF1"))
        + ("; proportional for everyone." if proportional_for_all
           else "; not proportional for everyone."))
    return lines


def agent_labels(poll_id: int, scope: str) -> dict:
    """``{user_id: readable name}``, for logs that read in human terms.

    Ballots are anonymous to the other participants, so a simulated housemate
    is numbered rather than named and a real one is shown by the address they
    registered with -- which is what the admin sees in the GUI anyway.
    """
    labels, simulated = {}, 0
    for participant in adapters.fetch_participants(poll_id, scope):
        if participant["is_dummy"]:
            simulated += 1
            labels[participant["user_id"]] = f"simulated housemate #{simulated}"
        else:
            labels[participant["user_id"]] = participant["email"]
    return labels


def _encode(bundles: dict) -> list[str]:
    """Serialise an allocation for ``execution_logs.outcome``.

    One token per agent, ``<user id>:<item>|<item>``.  The package stores an
    outcome as comma-separated tokens and shows verbatim any token that is not
    a bare option id, so an allocation survives the round trip -- and keeping
    the user id in front is what lets our results page show each housemate
    their own bundle.
    """
    return [f"{agent}:{'|'.join(map(str, bundle))}"
            for agent, bundle in sorted(bundles.items())]


# --- Our own rule: round-robin, which needs no library at all --------------

@rules.register_rule("round_robin_audited", formats=("points",),
                     poll_types=("allocation",))
def round_robin_audited(poll_id: int, scope: str = adapters.SCOPE_ALL, **_):
    """Take turns picking the most-wanted item left; then audit the result.

    A rule is any function returning a :class:`rules.RuleResult`, and this one
    deliberately depends on nothing outside the standard library, so the
    application has a working allocation rule on a bare ``pip install
    comsocwebapp``.  The fairpyx rules registered below are the same idea with
    better algorithms behind them.

    Round-robin is the classic EF1 guarantee: going in a fixed order and always
    taking your favourite remaining item, nobody ends up envying anyone else by
    more than a single item.  The audit at the end checks that on the actual
    ballots rather than asserting it.
    """
    valuations = adapters.preference_matrix(poll_id, scope, by_name=True)
    labels = agent_labels(poll_id, scope)
    agents = sorted(valuations)
    items = [option["name"] for option in adapters.fetch_options(poll_id)]

    log = [f"Rule: round-robin (scope '{scope}'),"
           f" {len(agents)} agents over {len(items)} items."]
    if not agents:
        log.append("Nobody has cast a ballot yet, so there is nothing to divide.")
        return rules.RuleResult(outcome=[], log_lines=log)

    log.append("Picking order: " + ", ".join(str(labels.get(a, a)) for a in agents))
    log.append("Picks:")

    bundles = {agent: [] for agent in agents}
    remaining = list(items)
    turn = 0
    while remaining:
        agent = agents[turn % len(agents)]
        # Ties go to the item listed first, so the same ballots always produce
        # the same division -- an audit log nobody can reproduce is worthless.
        item = max(remaining, key=lambda name: (valuations[agent].get(name, 0),
                                                -remaining.index(name)))
        remaining.remove(item)
        bundles[agent].append(item)
        log.append(f"  round {turn // len(agents) + 1}:"
                   f" {labels.get(agent, agent)} takes {item}"
                   f" (worth {valuations[agent].get(item, 0)} to them)")
        turn += 1

    log.append("Allocation:")
    log += [f"  {labels.get(agent, agent)}: {', '.join(bundle) or '(nothing)'}"
            for agent, bundle in bundles.items()]
    log += fairness_report(valuations, bundles, labels)
    return rules.RuleResult(outcome=_encode(bundles), log_lines=log)


# --- Rules from the fairpyx library, each with the same audit --------------
# comsocwebapp ships `adapters.register_fairpyx_rule("round_robin")`, which is
# the one-line way to offer a library algorithm.  This application wants the
# fairness audit appended to every run log, so it registers the algorithms
# itself -- the adapter's `to_fairpyx_instance` still does the conversion, and
# only the log gets longer.  Any function in `fairpyx.algorithms` can go here.

def register_audited_fairpyx_rule(algorithm: str, headline: str):
    """Offer one fairpyx algorithm, with a fairness audit added to its log.

    Registers nothing when fairpyx is missing, so the admin's dropdown never
    offers a rule this installation cannot run.  Install it with::

        pip install "comsocwebapp[allocation] @ git+https://github.com/ariel-research/comsocwebapp"
    """
    if not adapters.fairpyx.available():
        return None

    @rules.register_rule(f"fairpyx_{algorithm}", formats=("points",),
                         poll_types=("allocation",))
    def _rule(poll_id: int, scope: str = adapters.SCOPE_ALL, **_):
        import fairpyx.algorithms
        from fairpyx import divide

        # Imported here rather than at module level: the library stays optional,
        # and the app starts on an installation that does not have it.
        instance = adapters.to_fairpyx_instance(poll_id, scope)
        bundles = divide(getattr(fairpyx.algorithms, algorithm), instance)

        valuations = adapters.preference_matrix(poll_id, scope, by_name=True)
        labels = agent_labels(poll_id, scope)
        log = [headline, f"Scope '{scope}', {len(bundles)} agents.", "Allocation:"]
        log += [f"  {labels.get(agent, agent)}:"
                f" {', '.join(map(str, bundle)) or '(nothing)'}"
                for agent, bundle in sorted(bundles.items())]
        log += fairness_report(valuations, bundles, labels)
        return rules.RuleResult(outcome=_encode(bundles), log_lines=log)

    return _rule


register_audited_fairpyx_rule(
    "round_robin",
    "Rule: fairpyx round-robin -- each agent in turn takes its favourite"
    " remaining item (EF1 on any valuations).")
register_audited_fairpyx_rule(
    "bidirectional_round_robin",
    "Rule: fairpyx bidirectional round-robin -- the order reverses every"
    " other round, which softens the last-picker penalty.")
register_audited_fairpyx_rule(
    "iterated_maximum_matching",
    "Rule: fairpyx iterated maximum matching -- each round hands out items so"
    " as to maximise the total value of that round.")
register_audited_fairpyx_rule(
    "almost_egalitarian_allocation",
    "Rule: fairpyx almost-egalitarian allocation -- pushes up the worst-off"
    " agent's value rather than the sum.")
adapters.register_fairpyx_rule(
    "high_multiplicity_fair_allocation",
    headline="Rule: fairpyx high-multiplicity fair allocation"
             " (envy-free and Pareto-optimal, when such an allocation exists)"
             " By Bredereck, Figiel, Kaczmarczyk, Knopa and Niedermeier.")
adapters.register_fairpyx_rule(
    "fair_division_under_cardinality_constraints",
    headline="Rule: fairpyx fair division under cardinality constraints"
             " (EF1 with cardinality constraints on categories)" \
             " By Biswas and Barman (2018).")



# --------------------------------------------------------------------------
# 3. Seeding -- runs once, on the first start
# --------------------------------------------------------------------------

def rescale_to_point_limit(poll_id: int, point_limit: int) -> None:
    """Make every simulated ballot total exactly ``point_limit``.

    A real housemate cannot submit anything else -- the ballot page rejects a
    total that misses the limit -- but ``generate_dummy_users`` draws each
    item's value independently for the ``points`` format, so the simulated
    ballots come out on wildly different scales.  Left that way, an agent who
    happened to draw high numbers looks starved by every fairness measure,
    because those measures compare an agent's bundle against its *own* total.
    Rescaling puts the simulated housemates on the same footing as the real
    ones and makes the audit mean something.
    """
    ballots = adapters.preference_matrix(poll_id, adapters.SCOPE_DUMMY, by_name=False)
    for user_id, ballot in ballots.items():
        total = sum(ballot.values())
        if total <= 0:
            continue
        scaled = {option_id: value * point_limit // total
                  for option_id, value in ballot.items()}
        # Integer division always undershoots; give the rounding remainder to
        # the item this ballot liked most, so the total lands exactly.
        scaled[max(scaled, key=lambda oid: scaled[oid])] += point_limit - sum(scaled.values())
        dummy.set_dummy_preferences(user_id, poll_id, scaled)


def seed(app):
    """Create the database only if it does not exist yet.

    Restarting the app must never throw away ballots that were already cast.
    To start over, delete the file at CONFIG["DATABASE_FILE"] and run again.
    """
    with app.app_context():
        if not db.ensure_db():
            print(f"Using the existing database at {app.config['DATABASE_FILE']}.")
            return

        HOUSEMATES = 5
        # (name, description, cost).  Cost is not collected for an allocation --
        # it is the participatory-budgeting column -- so it stays 0 and the
        # ballot page does not show it.  Keep commas out of the *names*: an
        # outcome is stored as a comma-separated list of bundles.
        ITEMS = [
            ("The corner sofa", "Three-seater; the one everybody naps on", 0),
            ("The espresso machine", "Bought together in the first year; still going", 0),
            ("The 55-inch TV", "Wall-mounted in the living room", 0),
            ("The dining table", "Solid oak; seats six with the leaf in", 0),
            ("The bookshelf wall", "Four units; holds the whole collection", 0),
            ("The washing machine", "Nine kilos; five years old", 0),
            ("The road bike", "Barely ridden since the move", 0),
            ("The standing desk", "Adjustable; two thesis chapters written at it", 0),
        ]

        auth.create_user("admin@example.com", "admin", is_admin=True)
        poll_id = poll.create_poll(
            "The lease is up: dividing the flat",
            pref_format="points",     # a ballot spreads points over the items
            poll_type="allocation",   # ... and the problem is to hand out bundles
            budget_limit=POINT_LIMIT,  # what the type says it is: points per ballot
            status="open",
            options=ITEMS,
        )

        # A few simulated housemates, so a rule has something to chew on before
        # the real ones arrive.  "exponential" gives lopsided tastes -- most
        # items worth little, one or two worth a lot -- which is where the
        # fairness guarantees actually get tested.
        dummy.generate_dummy_users(poll_id, HOUSEMATES, distribution="exponential",
                                   low=0, high=POINT_LIMIT, seed=7)
        rescale_to_point_limit(poll_id, POINT_LIMIT)

        print("Admin login: admin@example.com / admin")
        print(f"Rules available: {', '.join(rules.available_rules(adapters.fetch_poll(poll_id)))}")
        for _ in range(HOUSEMATES):
            # One personal invitation each: it registers a single housemate and
            # is spent on first use, so a link cannot be passed around.
            token = auth.create_invitation(poll_id)
            print(f"Personal invitation:"
                  f" http://127.0.0.1:{app.config['PORT']}/auth/invite/{token}")


# --------------------------------------------------------------------------
# 4. Entry point
# --------------------------------------------------------------------------

def build_app():
    """Application factory -- also usable as `flask --app app:build_app run`."""
    return create_app(CONFIG, instance_path=os.path.dirname(CONFIG["DATABASE_FILE"]))


app = build_app()
seed(app)

if __name__ == "__main__":
    port = app.config["PORT"]
    # The redirect URI to register with each configured OAuth provider.
    for label, uri in oauth.redirect_uris(f"http://127.0.0.1:{port}", app):
        print(f"Register this redirect URI in the {label} console: {uri}")
    app.run(port=port, debug=True)
