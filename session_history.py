"""Read-only analysis of completed BIOE sessions. Never modifies saved sessions."""
import csv
import json
from pathlib import Path
from statistics import mean, median


def rows(folder, name):
    path = folder / (name + '.csv')
    if not path.exists():
        return []
    with path.open(newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


def marker_bounds(markers):
    # Require EXACTLY one properly ordered pair; unmatched, repeated markers invalidate.
    sequence = [(m.get('event'), int(m['t_us'])) for m in markers if m.get('event') in ('RECORD_START', 'RECORD_STOP')]
    if len(sequence) != 2 or [x[0] for x in sequence] != ['RECORD_START', 'RECORD_STOP']:
        return None
    return (sequence[0][1], sequence[1][1]) if sequence[1][1] > sequence[0][1] else None


def analyze_session(folder, detailed=False):
    folder = Path(folder)
    meta_path = folder / 'session.json'
    if not meta_path.exists():
        raise FileNotFoundError('No session metadata')
    meta = json.loads(meta_path.read_text())
    completed = bool(meta.get('ended_utc'))
    marks = rows(folder, 'markers')
    bounds = marker_bounds(marks)
    valid = completed and meta.get('state') == 'CLOSED' and bounds is not None
    motors = rows(folder, 'motor_events')
    emg = rows(folder, 'emg')
    states = rows(folder, 'emg_state')
    # Historical session is immutable. Include only the episode interval in episode metrics.
    selection = lambda data: [r for r in data if bounds and bounds[0] <= int(r['t_us']) <= bounds[1]]
    selected_motors = selection(motors) if valid else []
    selected_states = selection(states) if valid else []
    selected_emg = selection(emg) if valid else []
    on_events = sorted([m for m in selected_motors if m['event'] == 'ON'], key=lambda x:int(x['t_us']))
    # Back-to-back Python commands are classified together within 100 ms. Not proof of physical simultaneity.
    groups=[]
    for event in on_events:
        t=int(event['t_us']);device=event['device']
        if groups and t-groups[-1]['last_us']<=100_000 and device not in groups[-1]['devices']:
            groups[-1]['devices'].append(device);groups[-1]['last_us']=t
        else:
            groups.append({'first_us':t,'last_us':t,'devices':[device]})
    counts={'M1_only':0,'M2_only':0,'both':0,'M1_pulses':0,'M2_pulses':0}
    for g in groups:
        key='both' if set(g['devices'])=={'M1','M2'} else g['devices'][0]+'_only'
        counts[key]+=1
    for event in on_events:
        counts[event['device']+'_pulses']+=1
    amplitudes={k:[int(r[k]) for r in selected_states] for k in ('e1_amp','e2_amp')}
    active={k:[int(r[k]) for r in selected_states] for k in ('e1_active','e2_active')}
    stats={'cue_counts':counts,'peak_activation':{'E1':max(amplitudes['e1_amp'],default=None),'E2':max(amplitudes['e2_amp'],default=None)},
           'active_percentage':{key.upper().replace('_ACTIVE',''):round(100*mean(values),1) if values else None for key,values in active.items()},
           'state_samples':len(selected_states),'raw_samples':len(selected_emg)}
    # Cue response begins on a NEW inactive->active transition after cue onset.
    # Use the original AmpuTrain 2s response window; co-activation requires overlapping flags.
    transitions={'E1':[],'E2':[]};previous={'E1':None,'E2':None}
    sorted_states=sorted(selected_states,key=lambda r:int(r['t_us']))
    for r in sorted_states:
        for device,col in (('E1','e1_active'),('E2','e2_active')):
            value=int(r[col]);
            if previous[device]==0 and value==1:transitions[device].append(int(r['t_us']))
            previous[device]=value
    response_delays=[];responses=0;missing=0;cue_results=[]
    for g in groups:
        t=g['first_us'];target={'E1'} if g['devices']==['M1'] else {'E2'} if g['devices']==['M2'] else {'E1','E2'}
        cross={e:next((v for v in transitions[e] if t<=v<=t+2_000_000),None) for e in target}
        success=all(v is not None for v in cross.values())
        if success and len(target)==2:
            # Both signals must overlap, not merely cross at different points in the window.
            success=any(t<=int(s['t_us'])<=t+2_000_000 and int(s['e1_active']) and int(s['e2_active']) for s in sorted_states)
        elif success and len(target)==1:
            other = 'e2_active' if 'E1' in target else 'e1_active'
            # Single-muscle trials fail if the other channel becomes active during the response window.
            success=not any(t<=int(s['t_us'])<=t+2_000_000 and int(s[other]) for s in sorted_states)
        if success:
            responses+=1;delay=(max(cross.values())-t)/1000;response_delays.append(delay)
        else:
            missing+=1;delay=None
        cue_results.append({'t_us':t,'cue':'+'.join(g['devices']),'response':success,'latency_ms':round(delay,1) if delay is not None else None})
    stats.update({'responded_cues':responses,'missed_cues':missing,'response_rate_pct':round(100*responses/len(groups),1) if groups else None,
                  'mean_latency_ms':round(mean(response_delays),1) if response_delays else None,
                  'median_latency_ms':round(median(response_delays),1) if response_delays else None,
                  'cue_sync_tolerance_ms':100,'response_window_ms':2000})
    result={'id':folder.name,'started_utc':meta.get('started_utc'),'ended_utc':meta.get('ended_utc'),
            'state':meta.get('state','RUNNING'), 'completed':completed,'valid_episode':bool(valid),
            'episode':{'start_us':bounds[0],'stop_us':bounds[1],'duration_s':round((bounds[1]-bounds[0])/1e6,2)} if valid else None,
            'samples':meta.get('samples',len(emg)),'configuration':meta.get('episode_configuration') or {
                'calibration':meta.get('calibration_at_start',{}),'motors':meta.get('motors_at_start',{}),'rate':meta.get('rate_at_start')},
            'stats':stats if valid else None}
    if detailed:
        result['markers']=marks
        result['cue_results']=cue_results
        # Downsample only the read-only preview; calculations above use complete stored data.
        sample_preview = lambda data,limit=5000: data[::max(1,(len(data)+limit-1)//limit)]
        result['timeline']={'emg':sample_preview(selected_emg),'emg_state':sample_preview(selected_states),'motor_events':selected_motors} if valid else {'emg':sample_preview(emg),'emg_state':sample_preview(states),'motor_events':motors}
    return result


def list_sessions(root):
    root=Path(root)
    out=[]
    if root.exists():
        for folder in sorted(root.glob('session_*'),reverse=True):
            try:out.append(analyze_session(folder))
            except (OSError,ValueError,KeyError):continue
    valid=[s for s in out if s['valid_episode']]
    rates=[s['stats']['response_rate_pct'] for s in valid if s['stats']['response_rate_pct'] is not None]
    return {'sessions':out,'overview':{'total':len(out),'valid_episodes':len(valid), 'incomplete':len(out)-len(valid),
             'average_response_rate_pct':round(mean(rates),1) if rates else None}}


def get_session(root,id):
    folder=(Path(root)/id).resolve();base=Path(root).resolve()
    if folder.parent!=base or not id.startswith('session_'):raise ValueError('Invalid session')
    if not folder.is_dir():raise FileNotFoundError('Session does not exist')
    return analyze_session(folder, detailed=True)
