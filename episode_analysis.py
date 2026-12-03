"""Post-marker descriptive episode metrics; no automatic threshold changes."""
import csv
from pathlib import Path

def summarize(folder):
    if not folder:return []
    folder=Path(folder)
    markers=folder/'markers.csv';states=folder/'emg_state.csv'
    if not (markers.exists() and states.exists()):return []
    try:
        with markers.open(newline='') as f:marks=list(csv.DictReader(f))
        with states.open(newline='') as f:rows=list(csv.DictReader(f))
    except (OSError,ValueError):return []
    intervals=[];start=None
    for m in marks:
        if m.get('event')=='RECORD_START':start=int(m['t_us'])
        elif m.get('event')=='RECORD_STOP' and start is not None:
            end=int(m['t_us'])
            if end>=start:intervals.append((start,end))
            start=None
    out=[]
    for k,(a,b) in enumerate(intervals,1):
        selected=[r for r in rows if a<=int(r['t_us'])<=b]
        n=len(selected)
        if not n:continue
        vals=lambda key:[int(r[key]) for r in selected]
        e1=vals('e1_active');e2=vals('e2_active')
        a1=vals('e1_amp');a2=vals('e2_amp')
        out.append({'episode':k,'start_us':a,'end_us':b,'duration_s':round((b-a)/1e6,2),'samples':n,
            'e1_active_pct':round(sum(e1)*100/n,1),'e2_active_pct':round(sum(e2)*100/n,1),
            'both_active_pct':round(sum(x and y for x,y in zip(e1,e2))*100/n,1),
            'e1_avg_amp':round(sum(a1)/n,1),'e2_avg_amp':round(sum(a2)/n,1),
            'e1_peak_amp':max(a1),'e2_peak_amp':max(a2)})
    return out
