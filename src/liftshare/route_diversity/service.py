from ..domain import InputError, integer, number
from .contracts import RankTuning, Selection
from .ordering import choose, decision_metrics


def resolve_policy(query, section):
    """Resolve the ranking policy for one search ticket.

    The flat ``config.ranking`` mapping is the legacy single-policy form and is
    honored exactly as before. A release may additionally declare named
    ``profiles``; a ticket selects one through ``context.sort_profile`` so a
    shift release can route some trips to the new sorting while a guarded trip
    stays on the agreed legacy profile within the same edition.
    """
    if not isinstance(section, dict):
        raise InputError('invalid rank settings')
    profiles = section.get('profiles')
    requested = query.loading_requirements.get('sort_profile')
    if requested is not None and not isinstance(requested, str):
        raise InputError('sort_profile must be a profile name')
    if requested:
        if not isinstance(profiles, dict) or requested not in profiles:
            raise InputError(f'unknown ranking profile: {requested}')
        override = profiles[requested]
        if not isinstance(override, dict):
            raise InputError('ranking profile must be an object')
        effective = {**section, **override}
        tune = RankTuning.parse(effective)
        provenance = {'profile': requested,
                      'ranking_version': effective.get('version', section.get('version')),
                      'profile_version': override.get('version')}
        return tune, effective, provenance
    tune = RankTuning.parse(section)
    return tune, section, {'profile': 'flat', 'ranking_version': section.get('version')}


def _base_rank(query, offers, source, frame):
    if source.pickup_revision != frame.pickup_revision:
        raise InputError('ordering received a different release')
    section = frame.data.get('config', {}).get('ranking', {})
    tune, policy_section, provenance = resolve_policy(query, section)
    if not offers:
        return Selection.absent('no-eligible-retrieval')
    filtered = tuple(item for item in offers if item.score >= tune.minimum)
    if not filtered:
        return Selection.absent('below-retrieval-floor', evaluated=len(offers))
    choice = choose(query, filtered, source, tune, policy_section)
    policy_evidence = {**provenance,
                       'parameters': {'minimum_score': tune.minimum, 'fresh_seconds': tune.horizon,
                                      'group_cap': tune.diversity,
                                      'similarity_penalty': number(policy_section.get('similarity_penalty', .18), 'redundancy penalty', 0, 1),
                                      'urgent_seconds': integer(policy_section.get('urgent_seconds', 900), 'urgency horizon', 1, 86400)}}
    collection_basis = choice.loading_summary | {'metrics':decision_metrics(query,choice,tune),
                                                'ranking_policy': policy_evidence}
    return Selection(choice.selected_loads,collection_basis,choice.cause)


def compact_proof(entry):
    return {'id':entry.record.key,'label':entry.record.label,
            'score':round(entry.score, 6),'routes':entry.scheduling_routes,'evidence':entry.collection_basis}


def reference_report(selected, limit):
    rows = []
    for position, item in enumerate(selected.selected_loads[:limit],1):
        collection_basis = compact_proof(item)
        collection_basis['position'] = position
        collection_basis['group'] = item.record.group
        rows.append(collection_basis)
    return {'results':rows,'selected':len(selected.selected_loads),'cause':selected.cause,'evidence':selected.loading_summary}


def compare_orders(reference, actual):
    base = {item.record.key:position for position,item in enumerate(reference,1)}
    differences = []
    for position, trial in enumerate(actual,1):
        previous = base.get(trial.record.key)
        if previous != position:
            differences.append({'key':trial.record.key,'from':previous,'to':position})
    new_ids = {trial.record.key for trial in actual}
    removed = [key for key in base if key not in new_ids]
    return {'moved':differences, 'removed':removed}


def score_intervals(selected):
    observations = [item.score for item in selected.selected_loads]
    if not observations:
        return {'low':None,'high':None,'gap':None,'ties':0}
    high = max(observations)
    low = min(observations)
    rounded = [round(value,9) for value in observations]
    return {'low':round(low,6),'high':round(high,6),'gap':round(high-low,6),
            'ties':len(rounded)-len(set(rounded))}


def explain_order(offered, selected, limit):
    info = reference_report(selected, limit)
    info['revision_to_order'] = compare_orders(offered, selected.selected_loads)
    info['score_band'] = score_intervals(selected)
    info['funnel'] = evidence_funnel(offered,selected)
    info['recall_to_selection'] = len(selected.selected_loads)/len(offered) if offered else 0.0
    return info


def select_position(selected, key):
    for position, item in enumerate(selected.selected_loads,1):
        if item.record.key == key:
            return position
    return None


def evidence_funnel(offered, selected):
    novel = {entry.record.key for entry in offered}
    accepted = {entry.record.key for entry in selected.selected_loads}
    if not accepted <= novel:
        raise InputError('ranking must preserve candidate provenance')
    return {'candidates':len(novel), 'selected':len(accepted), 'dropped':len(novel-accepted)}


from .ordering import final_policy


def rank(query, offers, source, frame):
    raw_choice = _base_rank(query,offers,source,frame)
    return final_policy(query,raw_choice)
