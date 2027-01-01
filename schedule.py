#!/usr/bin/env python3
"""HPCA HW2: concise, measured-edge adaptive SMT scheduling.

30/45 hardware pairs: 20 profile-diverse + 6 weak-link rescue + 4 matching
completion. 7 targeted screening rechecks and repeated 2s local validation.
"""
import functools
import itertools
import json
import math
import statistics
import time
import traceback
from pathlib import Path

import hpca_perf as perf

N = 10
INITIAL_EDGES = 20
MAX_EDGES = 30
SCREEN_MS = 550
SCREEN_REPEATS = 2
VALIDATE_MS = 2000
VALIDATE_REPEATS = 3
RECHECK_LIMIT = 7  # extra short samples, NOT 2-second validation

RESULTS = Path.cwd() / 'results'
TIMES = {}


def save(name, item):
    perf.record(name, item)


def stage(name, start):
    TIMES[name] = round(time.monotonic() - start, 3)
    perf.note(f"STAGE {name}: {TIMES[name]} s")
    save('timing.json', {'stages_seconds': TIMES, 'elapsed_seconds': round(sum(TIMES.values()), 3)})
    return time.monotonic()


def edge(a, b):
    return tuple(sorted((a, b)))


def matchings(remaining=tuple(range(N))):
    """945 combinatorial possibilities, not 945 hardware experiments."""
    if not remaining:
        yield ()
        return
    a = remaining[0]
    for b in remaining[1:]:
        rest = tuple(j for j in remaining if j not in (a, b))
        for tail in matchings(rest):
            yield (edge(a, b),) + tail


ALL_MATCHINGS = tuple(matchings())
ALL_EDGES = tuple(itertools.combinations(range(N), 2))


def choose_matching(weights):
    @functools.lru_cache(None)
    def dp(mask):
        if not mask:
            return 0.0, ()
        a = (mask & -mask).bit_length() - 1
        tail_mask = mask ^ (1 << a)
        answer = (-math.inf, ())
        for b in range(a + 1, N):
            if not (tail_mask & (1 << b)) or (a, b) not in weights:
                continue
            child, pairs = dp(tail_mask ^ (1 << b))
            if weights[(a, b)] + child > answer[0]:
                answer = (weights[(a, b)] + child, ((a, b),) + pairs)
        return answer
    score, pairs = dp((1 << N) - 1)
    if not math.isfinite(score):
        raise RuntimeError('No perfect matching among measured edges')
    return pairs, score


def normal(values):
    xs = [math.log1p(max(0.0, v or 0.0)) for v in values]
    low, high = min(xs), max(xs)
    return [(x - low) / max(high - low, 1e-10) for x in xs]


def predict(profiles):
    cache = normal([p['cache_miss_mpki'] for p in profiles])
    l1 = normal([p['l1_miss_mpki'] for p in profiles])
    # Memory-pressure estimate is evidence-guided, not a class oracle.
    pressure = [0.65 * cache[j] + 0.35 * l1[j] for j in range(N)]
    ipc = normal([1.0 / max(0.03, p['ipc']) for p in profiles])
    pressure = [0.85 * pressure[j] + 0.15 * ipc[j] for j in range(N)]
    # Complementary workloads have low shared-resource overlap.
    cost = {e: (0.65 * pressure[e[0]] * pressure[e[1]]
                + 0.25 * (1 - pressure[e[0]]) * (1 - pressure[e[1]])
                + 0.10 * (1 - abs(pressure[e[0]] - pressure[e[1]]))) for e in ALL_EDGES}
    return cost, pressure


def initial_candidates(cost, count=INITIAL_EDGES):
    ranked = sorted(ALL_MATCHINGS, key=lambda m: sum(cost[e] for e in m))
    picked = set(ranked[0])
    # Seed alternative complete schedules, not just highest ranked individual edges.
    seeds = [ranked[0]]
    for candidate in ranked[1:]:
        if all(len(set(candidate) & set(s)) <= 2 for s in seeds):
            seeds.append(candidate)
            picked.update(candidate)
        if len(seeds) == 3:
            break
    degree = lambda j: sum(j in e for e in picked)
    while len(picked) < count:
        # Spread measurements across all jobs and not just favorite profile types.
        eligible = (e for e in ALL_EDGES if e not in picked)
        best = min(eligible, key=lambda e: (cost[e] + 0.15 * (degree(e[0]) + degree(e[1])), e))
        picked.add(best)
    return sorted(picked)[:count], seeds


def estimated_missing(cost, measured):
    """Calibrate a profile-based prediction with ACTUAL measured SMT scores."""
    xs = [-cost[e] for e in measured]
    ys = [measured[e]['score'] for e in measured]
    xbar, ybar = statistics.mean(xs), statistics.mean(ys)
    denom = sum((x - xbar)**2 for x in xs)
    slope = (sum((x - xbar)*(y - ybar) for x, y in zip(xs, ys)) / denom
             if denom > 1e-10 else 0.0)
    # Avoid overconfident extrapolation from a noisy sample of ~20 pairs.
    slope = max(0.0, min(slope, 1.5))
    return {e: ybar + slope * (-cost[e] - xbar) for e in ALL_EDGES}


def next_edges(measured, cost, batch=2):
    """Buy the one/two missing edges of a promising complete matching."""
    known = {e: v['score'] for e, v in measured.items()}
    incumbent, incumbent_score = choose_matching(known)
    predicted = estimated_missing(cost, measured)
    options = []
    for matching in ALL_MATCHINGS:
        missing = tuple(e for e in matching if e not in known)
        if not 1 <= len(missing) <= batch:
            continue
        estimate = sum(known[e] if e in known else predicted[e] for e in matching)
        priority = estimate - incumbent_score + 0.035 * len(missing)
        options.append((priority, matching, missing))
    options.sort(key=lambda x: (-x[0], x[2]))
    proposed = list(options[0][2]) if options else []
    degrees = {j: sum(j in e for e in known) for j in range(N)}
    ranked_global = sorted((e for e in ALL_EDGES if e not in known),
                           key=lambda e: (-(predicted[e] - .04 *
                                             (degrees[e[0]] + degrees[e[1]])), e))
    if len(proposed) < batch:
        proposed.extend(e for e in ranked_global if e not in proposed)
    proposed = proposed[:batch]
    if len(set(proposed)) != batch or any(e in known for e in proposed):
        raise AssertionError('Invalid adaptive pair batch')
    return proposed, {'incumbent': incumbent, 'incumbent_screen_total': incumbent_score,
                      'selected': proposed,
                      'top_completion': options[0][1] if options else None}



def rescue_edges(measured, cost, batch=2):
    """Explore complete two-pair swaps involving poorly performing edges.

    A measured matching may retain a terrible edge only because both bridge
    edges needed to replace it were never profiled. Reserve full two-edge
    measurement batches for such feasible swaps, rather than a lone edge
    that cannot form a valid new complete matching.
    """
    known = {e: row['score'] for e, row in measured.items()}
    leader, _ = choose_matching(known)
    predicted = estimated_missing(cost, measured)
    weakest = min(leader, key=lambda e: known[e])
    options = []
    for i, j in itertools.combinations(range(5), 2):
        (a, b), (c, d) = leader[i], leader[j]
        for replacement in ((edge(a, c), edge(b, d)),
                            (edge(a, d), edge(b, c))):
            missing = tuple(e for e in replacement if e not in known)
            if not 1 <= len(missing) <= batch:
                continue
            estimated_gain = (sum(known[e] if e in known else predicted[e]
                                  for e in replacement) - known[(a, b)] - known[(c, d)])
            # Unknown bridge edges receive a modest exploration bonus; swaps
            # that replace the worst known edge receive additional priority.
            priority = estimated_gain + .085 * len(missing)
            if weakest in (leader[i], leader[j]):
                priority += .14
            options.append((priority, missing))
    options.sort(key=lambda row: (-row[0], row[1]))
    chosen = list(options[0][1]) if options else []
    # A one-missing-edge bridge leaves one more exploration slot this round.
    if len(chosen) < batch:
        extras, _ = next_edges(measured, cost, batch=batch)
        chosen.extend(e for e in extras if e not in known and e not in chosen)
    if len(chosen) < batch:
        chosen.extend(e for e in ALL_EDGES if e not in known and e not in chosen)
    chosen = chosen[:batch]
    assert len(chosen) == batch and len(set(chosen)) == batch
    assert all(e not in known for e in chosen)
    return chosen, {'weakest_measured_pair': weakest,
                    'leader': leader, 'selected': chosen,
                    'policy': 'measured weak-link two-pair swap'}


def read_pair_trials(serial, cpus, a, b, repeats):
    rows, warnings = perf.measurement_series(
        serial, cpus, [(a, cpus[0]), (b, cpus[1])],
        repeats=repeats, duration=SCREEN_MS)
    trials = [[row['jobs'][str(a)]['ipc'], row['jobs'][str(b)]['ipc']]
              for row in rows]
    return trials, warnings


def score_screen_trials(trials, a, b, cpus, baseline):
    pa = statistics.median(r[0] for r in trials)
    pb = statistics.median(r[1] for r in trials)
    return {'score': pa/baseline[(a, cpus[0])] + pb/baseline[(b, cpus[1])],
            'paired_a': pa, 'paired_b': pb, 'samples': len(trials),
            'paired_spreads': [perf.relative_spread([r[i] for r in trials])
                               for i in range(2)]}


def screen_pair(serial, cpus, a, b, baseline):
    # Paired-only short screening; final score uses fresh local solo baselines.
    trials, warnings = read_pair_trials(serial, cpus, a, b, SCREEN_REPEATS)
    return {**score_screen_trials(trials, a, b, cpus, baseline),
            'trial_ipcs': trials, 'warnings': warnings}


def recheck_decisive_pairs(serial, cpus, measured, baseline):
    """One extra short sample for the 5 leader and <=2 rival-only edges.

    Two screening samples produce an arithmetic mean.  With three, the IPC
    median cannot be moved by just one isolated outlier.  This is *not* a
    replacement for final 2-second solo+paired validation.
    """
    scores = {e: data['score'] for e, data in measured.items()}
    leader, _ = choose_matching(scores)
    rival = strongest_two_swap(leader, measured)
    relevant = sorted(set(leader) | set(rival or ()))[:RECHECK_LIMIT]
    for a, b in relevant:
        fresh, warnings = read_pair_trials(serial, cpus, a, b, repeats=1)
        row = measured[(a, b)]
        row['trial_ipcs'].extend(fresh)
        row.update(score_screen_trials(row['trial_ipcs'], a, b, cpus, baseline))
        row['warnings'].extend(warnings)
    return {'rechecked_edges': relevant, 'count': len(relevant),
            'policy': 'third screening trial for initial leader and closest complete two-swap'}


def validate_pair(serial, cpus, a, b):
    """Three temporally local SOLO A -> SOLO B -> PAIRED triplets."""
    rows = []
    for _ in range(VALIDATE_REPEATS):
        ra, _ = perf.measurement_series(serial, cpus, [(a, cpus[0])], 1, duration=VALIDATE_MS)
        rb, _ = perf.measurement_series(serial, cpus, [(b, cpus[1])], 1, duration=VALIDATE_MS)
        rp, _ = perf.measurement_series(serial, cpus, [(a, cpus[0]), (b, cpus[1])], 1, duration=VALIDATE_MS)
        rows.append([ra[0]['jobs'][str(a)]['ipc'], rb[0]['jobs'][str(b)]['ipc'],
                     rp[0]['jobs'][str(a)]['ipc'], rp[0]['jobs'][str(b)]['ipc']])
    sa, sb, pa, pb = [statistics.median(r[i] for r in rows) for i in range(4)]
    spreads = [(max(r[i] for r in rows) - min(r[i] for r in rows)) /
               statistics.median(r[i] for r in rows) for i in range(4)]
    return {'alone_a': sa, 'alone_b': sb, 'ipc_a': pa, 'ipc_b': pb,
            'score': pa/sa + pb/sb, 'spreads': spreads, 'trial_ipcs': rows,
            'trial_scores': [r[2]/r[0] + r[3]/r[1] for r in rows]}


def strongest_two_swap(best, measured):
    champion_score = sum(measured[e]['score'] for e in best)
    options = []
    for i, j in itertools.combinations(range(5), 2):
        (a, b), (c, d) = best[i], best[j]
        for x, y in (((edge(a,c), edge(b,d))), ((edge(a,d), edge(b,c)))):
            if x not in measured or y not in measured:
                continue
            swap = tuple(sorted(e for k, e in enumerate(best) if k not in (i, j)) + sorted((x, y)))
            gain = sum(measured[e]['score'] for e in swap) - champion_score
            options.append((gain, swap))
    return max(options, default=(None, None), key=lambda x: x[0])[1]


def main():
    started = time.monotonic()
    RESULTS.mkdir(parents=True, exist_ok=True)
    (Path.cwd() / 'schedule.txt').unlink(missing_ok=True)
    (RESULTS / 'progress.log').write_text('')
    (RESULTS / 'commands.txt').write_text('')
    serial, cpus = perf.configuration()
    perf.build()
    # Keep the Python controller away from measured SMT core if possible.
    spare = __import__('os').sched_getaffinity(0) - set(cpus)
    if spare:
        __import__('os').sched_setaffinity(0, spare)
    t = stage('build_and_setup', started)
    baselines, baseline_info = {}, {}
    for job in range(N):
        for cpu in cpus:
            records, warnings = perf.measurement_series(serial, cpus, [(job, cpu)], 2, duration=600)
            ipcs = [r['jobs'][str(job)]['ipc'] for r in records]
            baselines[(job, cpu)] = statistics.median(ipcs)
            baseline_info[f'{job}:{cpu}'] = {'ipcs': ipcs, 'warnings': warnings}
    save('standalone.json', baseline_info)
    t = stage('solo_baselines', t)
    profiles = []
    for job in range(N):
        p = {'job': job, 'ipc': sum(baselines[(job,c)] for c in cpus)/2,
             'warnings': []}
        for label, ev in (('cache', perf.CACHE_EVENTS), ('l1', perf.L1_EVENTS)):
            try:
                rows, w = perf.measurement_series(serial, cpus, [(job,cpus[0])], 1, events=ev, duration=550)
                p[label] = perf.median_counters(rows, job)
                p['warnings'].extend(w)
            except Exception as ex:
                p[label] = {}
                p['warnings'].append(f'{label} unavailable: {ex}')
        ca, l1 = p['cache'], p['l1']
        p['cache_miss_mpki'] = 1000*ca.get('cache-misses',0)/ca['instructions'] if ca.get('instructions',0) else 0
        p['l1_miss_mpki'] = 1000*l1.get('L1-dcache-load-misses',0)/l1['instructions'] if l1.get('instructions',0) else 0
        p['classification'] = ('memory-bound' if p['ipc'] < 1.0 and
                               (p['cache_miss_mpki'] > 3 or p['l1_miss_mpki'] > 4)
                               else 'compute-bound')
        p['memory_sampling'] = perf.sample_memory(serial, cpus, job)
        profiles.append(p)
        save('profiles.json', profiles)
    t = stage('perf_profiles_and_samples', t)
    cost, pressure = predict(profiles)
    initial, seed_matchings = initial_candidates(cost)
    save('candidate_plan.json', {'initial_edges': initial, 'profile_seed_schedules': seed_matchings,
                                 'planned_budget': MAX_EDGES, 'pressure': pressure})
    measured, exploration = {}, []
    for a,b in initial:
        measured[(a,b)] = screen_pair(serial,cpus,a,b,baselines)
    for round_id in range((MAX_EDGES-len(measured))//2):
        if round_id in (0, 2, 4):
            proposed, explain = rescue_edges(measured, cost)
            explain['type'] = 'weak_pair_rescue'
        else:
            proposed, explain = next_edges(measured, cost)
            explain['type'] = 'matching_completion'
        explain['round'] = round_id + 1
        exploration.append(explain)
        for a,b in proposed:
            measured[(a,b)] = screen_pair(serial,cpus,a,b,baselines)
    save('adaptive_search.json', exploration)
    t = stage('adaptive_pair_screening', t)
    stability_audit = recheck_decisive_pairs(serial, cpus, measured, baselines)
    save('stability_rechecks.json', stability_audit)
    save('pair_measurements.json', {f'{a}-{b}':r for (a,b),r in measured.items()})
    t = stage('decisive_short_rechecks', t)
    weights = {e: r['score'] for e, r in measured.items()}
    leader, screen_total = choose_matching(weights)
    rival = strongest_two_swap(leader, measured)
    finalists = [leader] + ([rival] if rival is not None and set(rival) != set(leader) else [])
    save('search_history.json', {'measured_edges': len(measured),
                                 'screen_leader': leader, 'screen_leader_score': screen_total/5,
                                 'validation_finalists': finalists})
    checked = {}
    for a,b in sorted(set(e for candidate in finalists for e in candidate)):
        checked[(a,b)] = validate_pair(serial, cpus, a, b)
        save('validation.json', {f'{x}-{y}':r for (x,y),r in checked.items()})
    t = stage('final_2s_validation', t)
    scores = [(sum(checked[e]['score'] for e in match)/5, match) for match in finalists]
    scores.sort(key=lambda row: -row[0])
    # A 0.01 margin avoids swapping on tiny measured IPC differences.
    leader_score = next(score for score, m in scores if m == leader)
    winner_score, winner = scores[0]
    final = winner if winner_score > leader_score + .01 else leader
    final_score = sum(checked[e]['score'] for e in final)/5
    variability = [f'{a}-{b}' for (a,b),v in checked.items() if max(v['spreads']) > .15]
    summary = {'algorithm': 'Adaptive-Rescue: 20 profile-diverse + 6 weak-link rescue + 4 completion, 7 decisive rechecks',
               'serial': serial, 'cpus': cpus, 'final': final, 'final_score': final_score,
               'candidate_count': len(measured), 'screening_rechecks': stability_audit['count'],
               'screening_variable_pairs': [f'{a}-{b}' for (a,b),row in measured.items()
                                            if max(row['paired_spreads']) > .12],
               'reverse_orientations_screened': 0,
               'validated_edges': len(checked), 'validated_schedule_scores':
               [{'matching':m,'score':score} for score,m in scores],
               'final_pair_details': [{'pair':e, **checked[e]} for e in final],
               'classification': {str(p['job']):p['classification'] for p in profiles},
               'variable_validation_pairs': variability,
               'measurement_reliability': ('VARIABLE: inspect validation.json' if variability else 'No >15% IPC spreads observed'),
               'timing_seconds': TIMES}
    save('summary.json',summary)
    (Path.cwd() / 'schedule.txt').write_text(''.join(f'{a} {b}\n' for a,b in final))
    stage('write_schedule',t)
    summary['timing_seconds'] = TIMES
    save('summary.json', summary)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        RESULTS.mkdir(parents=True, exist_ok=True)
        (RESULTS / 'failure.log').write_text(traceback.format_exc())
        raise
