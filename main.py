import os, json, math, hashlib, sys, time, re
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import requests
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

ROOT=Path(__file__).parent
LOC=json.loads((ROOT/'locations.json').read_text())
TRIP=json.loads((ROOT/'trip_config.json').read_text())
STATE=ROOT/'state.json'
S=requests.Session(); S.headers['User-Agent']='AtlanticWeatherRadar/1.0 personal weather monitor'
MAR='https://marine-api.open-meteo.com/v1/marine'
WEATHER='https://api.open-meteo.com/v1/forecast'
IPMA='https://api.ipma.pt/open-data/forecast/warnings/warnings_www.json'
AVI='https://aviationweather.gov/api/data/'
MV='wave_height,wave_direction,wave_period,swell_wave_height,swell_wave_direction,swell_wave_period,wind_wave_height,wind_wave_direction,wind_wave_period,sea_level_height_msl'
WV='wind_speed_10m,wind_direction_10m,wind_gusts_10m,temperature_2m,pressure_msl,precipitation,weather_code,visibility,cloud_cover'

def get(url, params=None):
    r=S.get(url,params=params,timeout=45); r.raise_for_status()
    return [] if r.status_code==204 else r.json()

def send(message, photo=None, keyboard=False):
    if '--dry-run' in sys.argv:
        print(message); return
    base='https://api.telegram.org/bot'+os.environ['TELEGRAM_BOT_TOKEN']+'/'
    data={'chat_id':os.environ['TELEGRAM_CHAT_ID']}
    if keyboard:
        data['reply_markup']=json.dumps({'keyboard':[[{'text':'/now'},{'text':'/all'}],[{'text':'/azores'},{'text':'/madeira'}],[{'text':'/alerts'},{'text':'/tides'}]],'resize_keyboard':True,'is_persistent':True})
    if photo:
        if message: data['caption']=message
        with open(photo,'rb') as f: r=S.post(base+'sendPhoto',data=data,files={'photo':f},timeout=60)
    else:
        for start in range(0,len(message),3500):
            r=S.post(base+'sendMessage',data={**data,'text':message[start:start+3500],'link_preview_options':json.dumps({'is_disabled':True})},timeout=45)
            if not r.ok or not r.json().get('ok'): raise RuntimeError('Telegram sendMessage failed')
        return
    if not r.ok or not r.json().get('ok'): raise RuntimeError('Telegram sendPhoto failed')

def forecast(url, coords, variables, sea=False):
    source='Marine API' if sea else 'Weather API'
    results=[]
    for start in range(0,len(coords),3):
        batch=coords[start:start+3]
        p={'latitude':','.join(str(x[0]) for x in batch),'longitude':','.join(str(x[1]) for x in batch),'hourly':variables,'timezone':'GMT','forecast_days':7,'past_days':1 if sea else 0,'cell_selection':'sea' if sea else 'land'}
        for attempt in range(1,4):
            print(f'{source}: points {start+1}-{start+len(batch)}/{len(coords)}, attempt {attempt}',flush=True)
            try:
                r=S.get(url,params=p,timeout=(10,90))
                r.raise_for_status()
                result=r.json(); result=result if isinstance(result,list) else [result]
                if len(result)!=len(batch): raise ValueError('Unexpected number of forecast locations')
                results.extend(result)
                print(f'{source}: OK ({len(batch)} points)',flush=True)
                break
            except requests.RequestException as e:
                status=e.response.status_code if e.response is not None else None
                print(f'{source}: {type(e).__name__}, HTTP {status}',flush=True)
                if attempt==3 or (status is not None and status<500 and status not in (408,429)): raise
                time.sleep(10*attempt)
    return results

def offshore(p):
    _,lat,lon,b=p; a=math.radians(b)
    return lat+0.07*math.cos(a),lon+0.07*math.sin(a)/math.cos(math.radians(lat))

def rows(obj):
    h=obj['hourly']; return {datetime.fromisoformat(t).replace(tzinfo=timezone.utc):{k:v[i] for k,v in h.items() if k!='time'} for i,t in enumerate(h['time'])}

def score(m,w,b):
    h=m.get('wave_height'); d=m.get('wave_direction'); p=m.get('wave_period'); g=w.get('wind_gusts_10m')
    if any(v is None for v in (h,d,p,g)): return None
    exposure=0.65+0.35*max(0,math.cos(math.radians(d-b)))
    s=18*h*exposure+max(0,p-7)*2+max(0,g-25)*0.45
    sh,sd,sp=(m.get(k) for k in ('swell_wave_height','swell_wave_direction','swell_wave_period'))
    if None not in (sh,sd,sp): s=max(s,18*sh*(0.65+0.35*max(0,math.cos(math.radians(sd-b))))+max(0,sp-7)*3)
    return round(min(100,max(0,s)))

def warnings(data, cfg, now):
    result=[]
    for x in data:
        if x.get('idAreaAviso') not in cfg['regions'] or x.get('awarenessLevelID') not in ('yellow','orange','red'): continue
        try:
            end=datetime.fromisoformat(x['endTime']).replace(tzinfo=timezone.utc)
            if end<=now: continue
        except (ValueError,KeyError): pass
        result.append(x)
    return result

def warning_text(x):
    return f"{x.get('idAreaAviso')} {x.get('awarenessLevelID')} | {x.get('awarenessTypeName')} | {x.get('startTime')} – {x.get('endTime')} UTC\n{x.get('text','')}"

def island(name,cfg,now):
    pts=cfg['points']; marine=forecast(MAR,[offshore(p) for p in pts],MV,True)
    weather=forecast(WEATHER,[(p[1],p[2]) for p in pts]+[cfg['airport_coords']],WV)
    out=[]
    for p,m,w in zip(pts,marine,weather):
        mr,wr=rows(m),rows(w); values=[]
        for t,v in mr.items():
            if t>=now.replace(minute=0,second=0,microsecond=0) and t in wr:
                values.append((t,v,wr[t],score(v,wr[t],p[3])))
        out.append((p,values))
    return out,rows(weather[-1])

def summarize(data,hours,now):
    result=[]
    for p,values in data:
        selected=[x for x in values if now.replace(minute=0,second=0,microsecond=0)<=x[0]<now.replace(minute=0,second=0,microsecond=0)+timedelta(hours=hours)]
        good=[x for x in selected if x[3] is not None]
        if len(good)<hours*0.75: continue
        worst=max(x[3] for x in good); waves=max(x[1]['wave_height'] for x in good)
        result.append((worst,p[0],waves))
    return sorted(result)

def plot(name,cfg,data,now):
    fig,ax=plt.subplots(figsize=(11,5)); tz=ZoneInfo(cfg['tz'])
    for direction,b in [('N',0),('E',90),('S',180),('W',270)]:
        group=[v for p,v in data if ((p[3]+45)//90*90)%360==b]
        times=sorted({x[0] for v in group for x in v}); by={t:[] for t in times}
        for v in group:
            for t,m,w,s in v:
                if m.get('wave_height') is not None: by[t].append(m['wave_height'])
        ax.plot([t.astimezone(tz) for t in times],[max(by[t]) if by[t] else float('nan') for t in times],label=direction)
    ax.set(title=name+' | offshore significant wave height',ylabel='m'); ax.legend(); ax.grid(alpha=.25); fig.autofmt_xdate(); fig.tight_layout(); path=ROOT/'waves.png'; fig.savefig(path,dpi=130); plt.close(fig); return path

def compass(deg):
    if deg is None: return 'нет данных'
    return ['С ↓','СВ ↙','В ←','ЮВ ↖','Ю ↑','ЮЗ ↗','З →','СЗ ↘'][int((deg+22.5)//45)%8]

def mountain_report(cfg, now, map_rows=None):
    points=cfg.get('mountains',[])
    if not points: return '⛰ Горы: точки не настроены'
    tz=ZoneInfo(cfg['tz'])
    lines=['⛰ ГОРЫ | ближайшие 8 часов', 'Ветер и порывы в км/ч; направление — откуда дует.']
    for start in range(0,len(points),3):
        batch=points[start:start+3]
        try:
            forecasts=forecast(WEATHER,[(p[1],p[2]) for p in batch], 'wind_speed_10m,wind_direction_10m,wind_gusts_10m,temperature_2m,precipitation,visibility,cloud_cover')
        except Exception as e:
            print('Mountain Weather API:',type(e).__name__,flush=True)
            lines.extend(p[0]+': прогноз недоступен' for p in batch)
            continue
        for p,obj in zip(batch,forecasts):
            try:
                window=[(t,v) for t,v in rows(obj).items() if now.replace(minute=0,second=0,microsecond=0)<=t<now.replace(minute=0,second=0,microsecond=0)+timedelta(hours=8)]
                good=[(t,v) for t,v in window if v.get('wind_gusts_10m') is not None and v.get('wind_speed_10m') is not None]
                if len(good)<6: raise ValueError('Insufficient hours')
                t,v=max(good,key=lambda x:x[1]['wind_gusts_10m']);
                if map_rows is not None: map_rows.append((p,good))
                g=v['wind_gusts_10m']; wind=max(x[1]['wind_speed_10m'] for x in good)
                icon='🟢' if g<30 else '🟡' if g<50 else '🟠' if g<70 else '🔴'
                temps=[x[1]['temperature_2m'] for x in window if x[1].get('temperature_2m') is not None]
                temp=f' | {min(temps):.0f}…{max(temps):.0f} °C' if temps else ''
                lines.append(f"{icon} {p[0]}: ветер до {wind:.0f}, порывы до {g:.0f} ({t.astimezone(tz):%d.%m %H:%M}, {compass(v.get('wind_direction_10m'))}){temp}")
            except Exception as e:
                print('Mountain data:',p[0],type(e).__name__,flush=True)
                lines.append(p[0]+': недостаточно данных')
    
    return '\n'.join(lines)

def warning_ru(x,cfg):
    levels={'yellow':'жёлтый','orange':'оранжевый','red':'красный'}
    types={'precipitação':'осадки','vento':'ветер','agitação marítima':'волнение океана','trovoada':'гроза','neve':'снег','tempo quente':'жара','tempo frio':'холод','nevoeiro':'туман'}
    typ=x.get('awarenessTypeName',''); tz=ZoneInfo(cfg['tz'])
    def local(k):
        try: return datetime.fromisoformat(x[k]).replace(tzinfo=timezone.utc).astimezone(tz).strftime('%d.%m %H:%M')
        except (ValueError,KeyError): return '?'
    raw=x.get('text',''); phrase=raw.lower()
    summary=[]
    if 'precipitação' in phrase and 'forte' in phrase: summary.append('Местами сильные осадки')
    if 'trovoada' in phrase: summary.append('В тексте упоминаются грозы')
    return f"{levels.get(x.get('awarenessLevelID'), '?')} | {types.get(typ.lower(),typ)} | {local('startTime')} – {local('endTime')}"+(' | '+'; '.join(summary) if summary else '')+' | '+raw

def aviation_ru(raw):
    if not raw: return 'нет данных'
    winds=[]
    for d,v,g in re.findall(r'\b(\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?KT\b',raw):
        winds.append(('переменный' if d=='VRB' else compass(int(d)))+f' {int(v)*1.852:.0f} км/ч'+(f', порывы {int(g)*1.852:.0f}' if g else ''))
    notes=[]
    for code,label in [('TS','грозы'),('RA','дождь'),('DZ','морось'),('BR','дымка'),('FG','туман'),('TEMPO','временные изменения'),('PROB40','вероятность 40% для указанной группы'),('BECMG','постепенное изменение')]:
        if re.search(r'\b[+-]?[A-Z]*'+code+r'[A-Z]*\b',raw): notes.append(label)
    return '; '.join(dict.fromkeys(winds+notes)) or 'без расшифрованных явлений'

def island_map(name,cfg,data,mountains,now):
    from matplotlib.patches import Polygon, FancyArrowPatch
    from matplotlib.collections import LineCollection
    from matplotlib.path import Path as MarkerPath
    coast=json.loads((ROOT/'coastlines.json').read_text())[name]
    fig=plt.figure(figsize=(11,9),facecolor='#f4f8fb')
    ax=fig.add_axes([.035,.27,.93,.49]); ax.set_facecolor('#e4f1fa')
    xs=[x for poly in coast for x,y in poly]; ys=[y for poly in coast for x,y in poly]
    lat0=sum(p[1] for p,v in data)/len(data); ax.set_aspect(1/math.cos(math.radians(lat0)))
    ax.set_xlim(min(xs)-.045,max(xs)+.045); ax.set_ylim(min(ys)-.045,max(ys)+.045); ax.set_xticks([]); ax.set_yticks([])
    palette=['#23834a','#c9a015','#e78126','#ce3939','#7946a1']
    def color(v): return '#969da3' if v is None else palette[min(4,max(0,math.ceil(v/20)-1))]
    ranked={n:s for s,n,h in summarize(data,HOURS,now)}
    for poly in coast:
        ax.add_patch(Polygon(poly,closed=True,facecolor='#e5ead7',edgecolor='#64755d',linewidth=1))
        segments=list(zip(poly,poly[1:]+poly[:1])); colors=[]
        for a,b in segments:
            x,y=(a[0]+b[0])/2,(a[1]+b[1])/2
            near=min((p for p,v in data),key=lambda p:(p[2]-x)**2*math.cos(math.radians(lat0))**2+(p[1]-y)**2)
            colors.append(color(ranked.get(near[0])))
        ax.add_collection(LineCollection(segments,colors=colors,linewidths=5,zorder=3))
    for p,v in data: ax.scatter(p[2],p[1],s=22,c=color(ranked.get(p[0])),edgecolors='white',zorder=4)
    def arrow(target,x,y,d,c,length=.11):
        if d is None: return
        a=math.radians(d); dx=-length*math.sin(a); dy=-length*math.cos(a)
        target.add_patch(FancyArrowPatch((x-dx/2,y-dy/2),(x+dx/2,y+dy/2),transform=target.transAxes,arrowstyle='-|>',mutation_scale=20,lw=3.4,color=c,zorder=12))
    # Four direction cards: maximum values over the same eight-hour window.
    for side,title,pos in [('С','СЕВЕР',[.035,.79,.45,.13]),('В','ВОСТОК',[.515,.79,.45,.13]),('З','ЗАПАД',[.035,.13,.45,.13]),('Ю','ЮГ',[.515,.13,.45,.13])]:
        panel=fig.add_axes(pos); panel.set_xticks([]); panel.set_yticks([]); panel.set_facecolor('white')
        group=[(p,window(v,now)) for p,v in data if sector(p)==side]
        scores=[ranked[p[0]] for p,v in group if p[0] in ranked]; risk=max(scores) if scores and len(scores)==len(group) else None
        for spine in panel.spines.values(): spine.set_color(color(risk)); spine.set_linewidth(3)
        mm=[x[1] for p,v in group for x in v if x[1].get('wave_height') is not None]; ww=[x[2] for p,v in group for x in v if x[2].get('wind_gusts_10m') is not None]
        m=max(mm,key=lambda x:x['wave_height']) if mm else {}; w=max(ww,key=lambda x:x['wind_gusts_10m']) if ww else {}
        rains=[rain([x[2] for x in v]) for p,v in group]; r=max(rains) if rains and None not in rains else None
        panel.text(.04,.79,title,weight='bold',fontsize=15,color=color(risk),transform=panel.transAxes)
        panel.text(.04,.51,f"Волны {fmt(m.get('wave_height'),' м')} · {fmt(m.get('wave_period'),' сек')}",fontsize=12,transform=panel.transAxes)
        panel.text(.04,.27,f"Ветер {fmt(peak(ww,'wind_speed_10m'),' км/ч')} / пор. {fmt(w.get('wind_gusts_10m'),' км/ч')}",fontsize=11,transform=panel.transAxes)
        panel.text(.04,.06,f"Осадки за 8 ч: {fmt(r,' мм')}",fontsize=12,color='#195b98',transform=panel.transAxes)
        arrow(panel,.91,.61,m.get('wave_direction'),'#1976b9',.14); arrow(panel,.91,.27,w.get('wind_direction_10m'),'#222222',.14)
    # Mountain markers use the maximum gust in the same window, not a single hour.
    shortnames={'Serra da Barrosa':'Barrosa','Lagoa do Fogo':'Fogo','Serra da Tronqueira':'Tronqueira','Paul da Serra / Bica da Cana':'Paul da Serra','Pico do Arieiro':'Arieiro','Pico Ruivo':'Ruivo'}
    offsets={'Serra da Barrosa':(-20,-26),'Lagoa do Fogo':(12,21),'Pico do Ferro':(18,-23),'Pico do Arieiro':(23,-22),'Pico Ruivo':(-18,20),'Paul da Serra / Bica da Cana':(-14,21),'Encumeada':(-12,-27)}
    for p,values in mountains:
        if not values: continue
        t,v=max(values,key=lambda x:x[1]['wind_gusts_10m']); g=v['wind_gusts_10m']; c=palette[0 if g<30 else 1 if g<50 else 2 if g<70 else 3]
        x,y=p[2],p[1]; ax.scatter(x,y,s=100,c=c,edgecolors='white',zorder=8)
        ax.annotate(f"{shortnames.get(p[0],p[0])}\n{g:.0f} км/ч",(x,y),xytext=offsets.get(p[0],(0,17)),textcoords='offset points',ha='center',fontsize=10,weight='bold',arrowprops=dict(arrowstyle='-',color=c,lw=1.5),bbox=dict(facecolor='white',edgecolor=c,alpha=.94,pad=2),zorder=11)
    house=MarkerPath([(-1,0),(0,1),(1,0),(.7,0),(.7,-1),(-.7,-1),(-.7,0),(-1,0)])
    home=next(p for p,v in data if p[0]==cfg['home']); ax.scatter(home[2],home[1],marker=house,s=180,c='#234b96',zorder=10)
    ax.annotate(home[0],(home[2],home[1]),xytext=(0,-16),textcoords='offset points',ha='center',fontsize=10,weight='bold')
    a,b=cfg['airport_coords']; ax.scatter(b,a,marker='s',s=55,c='#333',zorder=9); ax.annotate('PDL' if cfg['airport']=='LPPD' else 'FNC',(b,a),xytext=(4,6),textcoords='offset points',fontsize=10,weight='bold')
    local=now.astimezone(ZoneInfo(cfg['tz'])).replace(minute=0,second=0,microsecond=0)
    fig.text(.5,.965,f'{name} · {local:%d.%m %H:%M}–{local+timedelta(hours=HOURS):%d.%m %H:%M}',ha='center',fontsize=19,weight='bold')
    fig.text(.5,.935,'Максимумы за 8 ч · осадки: сумма в самой дождливой точке стороны',ha='center',fontsize=10)
    fig.text(.035,.095,'Берег: индекс волнения (открытое море)',fontsize=11,weight='bold')
    for i,(label,c) in enumerate(zip(['низкий','умеренный','повышенный','сильный','очень сильный'],palette)):
        fig.text(.035+i*.19,.067,'● '+label,color=c,fontsize=10,weight='bold')
    fig.text(.035,.035,'Чёрная стрелка — ветер; синяя — волны (направление движения в момент максимума).',fontsize=10)
    fig.text(.035,.014,'Горы: цвет и число — максимальные порывы; серый берег — нет данных. Open-Meteo / GSHHG.',fontsize=9)
    path=ROOT/'island_map.png'; fig.savefig(path,dpi=160,facecolor=fig.get_facecolor()); plt.close(fig); return path

HOURS=8
TIDE_PAGE='https://webpages.ciencias.ulisboa.pt/~cmantunes/hidrografia/hidro_mares.html'
def sector(p): return ['С','В','Ю','З'][int((p[3]+45)//90)%4]
def icon(s): return '⚪' if s is None else '🟢' if s<=20 else '🟡' if s<=40 else '🟠' if s<=60 else '🔴' if s<=80 else '🟣'
def window(values,now,hours=HOURS):
    start=now.replace(minute=0,second=0,microsecond=0)
    return [x for x in values if start<=x[0]<start+timedelta(hours=hours)]
def metric(values,k):
    nums=[v.get(k) for v in values]; return [n for n in nums if n is not None]
def rain(values):
    n=metric(values,'precipitation'); return sum(n) if len(n)>=HOURS else None
def fmt(v,unit=''): return '—' if v is None else f'{v:.1f}{unit}'
def peak(values,k):
    nums=metric(values,k); return max(nums) if nums else None

def tides_plot(name,cfg,data,now):
    # Modelled total sea level, NOT an astronomical tide table; MSL datum.
    port='Ponta Delgada' if name=='São Miguel' else 'Funchal'
    values=next((v for p,v in data if p[0]==port),[])
    tz=ZoneInfo(cfg['tz']); local=now.astimezone(tz); start=local.replace(hour=0,minute=0,second=0,microsecond=0); end=start+timedelta(days=1)
    pts=[(t.astimezone(tz),m.get('sea_level_height_msl')) for t,m,w,s in values if start<=t.astimezone(tz)<=end and m.get('sea_level_height_msl') is not None]
    # Existing island() trims past hours; fetch full day from original marine endpoint if needed.
    if len(pts)<23:
        p=next(p for p in cfg['points'] if p[0]==port)
        obj=forecast(MAR,[offshore(p)],'sea_level_height_msl',True)[0]
        pts=[(t.astimezone(tz),v['sea_level_height_msl']) for t,v in rows(obj).items() if start<=t.astimezone(tz)<=end and v.get('sea_level_height_msl') is not None]
    if len(pts)<23: return None,'Приливы: НЕТ ДАННЫХ'
    import matplotlib.dates as md
    fig,ax=plt.subplots(figsize=(10,4)); ts,hs=zip(*pts); ax.plot(ts,hs,lw=2.5,color='#2476b5'); ax.axvspan(local,min(end,local+timedelta(hours=HOURS)),alpha=.15,color='#e7b52d'); ax.axvline(local,color='#555555',ls='--'); ax.set_xlim(start,end)
    ax.xaxis.set_major_locator(md.HourLocator(interval=3,tz=tz)); ax.xaxis.set_major_formatter(md.DateFormatter('%H:%M',tz=tz)); ax.set_ylabel('м относительно среднего уровня моря'); ax.grid(alpha=.25)
    extrema=[]
    for i in range(1,len(hs)-1):
        high=hs[i]>hs[i-1] and hs[i]>=hs[i+1]; low=hs[i]<hs[i-1] and hs[i]<=hs[i+1]
        if high or low:
            ax.scatter(ts[i],hs[i]); ax.annotate(f'{ts[i]:%H:%M} / {hs[i]:.2f} м',(ts[i],hs[i]),xytext=(0,12 if high else -18),textcoords='offset points',ha='center',fontsize=10); extrema.append(('↑ Максимум' if high else '↓ Минимум')+f' ~{ts[i]:%H:%M}')
    ax.set_title(f'{port} | {local:%d.%m} | модель уровня океана (не таблица приливов)',fontsize=12); fig.tight_layout(); path=ROOT/'tides.png'; fig.savefig(path,dpi=150,bbox_inches='tight'); plt.close(fig)
    return path,'Приливы: НЕТ ДАННЫХ. Модель уровня: '+', '.join(extrema)

def commands(state,focus):
    if '--dry-run' in sys.argv: return set(),False,False
    token=os.environ['TELEGRAM_BOT_TOKEN']; base='https://api.telegram.org/bot'+token+'/'
    requested=set(); tide_only=False; alert_only=False
    try:
        r=S.post(base+'getUpdates',data={'offset':state.get('_offset',0),'timeout':0,'allowed_updates':'["message"]'},timeout=20); r.raise_for_status(); result=r.json(); assert result['ok']
        for u in result['result']:
            state['_offset']=max(state.get('_offset',0),u['update_id']+1); m=u.get('message',{})
            if str(m.get('chat',{}).get('id'))!=os.environ['TELEGRAM_CHAT_ID']: continue
            cmd=m.get('text','').split('@')[0].strip().lower()
            if cmd=='/now': requested.add(focus)
            elif cmd=='/azores': requested.add('São Miguel')
            elif cmd=='/madeira': requested.add('Madeira')
            elif cmd=='/all': requested.update(LOC)
            elif cmd=='/tides': tide_only=True
            elif cmd=='/alerts': alert_only=True
            elif cmd in ('/help','/start'): send('/now — основной остров\n/azores — Сан-Мигел\n/madeira — Мадейра\n/all — оба\n/tides — уровень океана\n/alerts — предупреждения\nКоманды обрабатываются при очередном запуске (обычно раз в час).',keyboard=True)
    except Exception as e: print('Telegram commands:',type(e).__name__,flush=True)
    return requested,tide_only,alert_only

def located_names(cfg,names,mountains=False):
    pts=cfg['mountains' if mountains else 'points']
    if mountains:
        middle=sum(p[2] for p in cfg['points'])/len(cfg['points'])
        return ', '.join(f"{p[0]} ({'З' if p[2]<middle-.06 else 'В' if p[2]>middle+.06 else 'центр'})" for p in pts if p[0] in names)
    return ', '.join(f'{p[0]} ({sector(p)})' for p in pts if p[0] in names)

def combine_images(map_path,tide_path):
    if not tide_path: return map_path
    import matplotlib.image as mpimg
    images=[mpimg.imread(str(p)) for p in (map_path,tide_path)]
    ratios=[im.shape[0]/im.shape[1] for im in images]
    fig=plt.figure(figsize=(12,12*sum(ratios)),facecolor='white')
    top=1
    for im,ratio in zip(images,ratios):
        height=ratio/sum(ratios); top-=height
        ax=fig.add_axes([0,top,1,height]); ax.imshow(im); ax.axis('off')
    path=ROOT/'report.png'; fig.savefig(path,dpi=130); plt.close(fig); return path

def compact_report(name,cfg,data,airport,mountains,ranked,alerts,warning_error,tide_text,now):
    msg=[f'🌊 {name} · 8 ч']
    candidates=[]
    for p,values in mountains:
        v=[x[1] for x in values]; g=peak(v,'wind_gusts_10m'); r=rain(v); vis=metric(v,'visibility')
        if g is not None and r is not None and len(vis)>=6 and g<50 and r<4 and min(vis)>=1000: candidates.append((g+5*r,p[0]))
    if candidates and not alerts and not warning_error:
        msg.append('🥾 По погоде: '+', '.join(n for _,n in sorted(candidates)[:2])+' (проверить открытие троп)')
    else: msg.append('🥾 Хайки: подходящие условия не подтверждены')
    msg.append('🏖 Купание: НЕТ ДАННЫХ')
    code='PDL' if cfg['airport']=='LPPD' else 'FNC'; aw=[v for t,v in window(list(airport.items()),now)]
    msg.append(f"✈️ {code}: порывы {fmt(peak(aw,'wind_gusts_10m'),' км/ч')} · задержки: НЕТ ДАННЫХ")
    msg.append(f'https://www.flightradar24.com/data/airports/{code.lower()}')
    msg.append('🌊 Приливы: НЕТ ДАННЫХ')
    if warning_error: msg.append('⚠️ IPMA: НЕТ ДАННЫХ')
    elif alerts: msg.append('⚠️ IPMA: '+', '.join(dict.fromkeys(str(x.get('awarenessTypeName','')) for x in alerts))+' — см. предупреждение')
    return '\n'.join(msg)

def main():
    now=datetime.now(timezone.utc); state=json.loads(STATE.read_text()) if STATE.exists() else {}
    focus=TRIP['after'] if now.astimezone(ZoneInfo('Atlantic/Madeira')).date().isoformat()>=TRIP['switch_date'] else TRIP['before']
    requested,tide_only,alert_only=commands(state,focus)
    try: official=get(IPMA); assert isinstance(official,list); warning_error=False
    except Exception: official=[]; warning_error=True
    for name in sorted(LOC,key=lambda n:n!=focus):
        cfg=LOC[name]; local=now.astimezone(ZoneInfo(cfg['tz'])); slot=local.strftime('%Y-%m-%d')+(' AM' if local.hour<19 else ' PM'); old=state.get(name,{})
        due='--force' in sys.argv or name in requested or (local.hour>=7 and old.get('slot')!=slot)
        alerts=warnings(official,cfg,now); ids={hashlib.sha256(json.dumps(x,sort_keys=True).encode()).hexdigest() for x in alerts}; prev=set(old.get('warnings',[]))
        if not warning_error:
            if ids-prev or alert_only: send('⚠️ IPMA | '+name+'\n'+ ('\n'.join(warning_ru(x,cfg) for x in alerts) if alerts else 'Нет действующих предупреждений.'))
            if prev-ids and not ids: send('IPMA | '+name+': ранее действовавшие предупреждения больше не активны.')
            old['warnings']=sorted(ids)
        elif not old.get('warning_error') or alert_only: send('⚠️ IPMA недоступен: '+name)
        old['warning_error']=warning_error
        mountains=[]; mountain_text=''
        mountain_text=mountain_report(cfg,now,mountains)
        mountain_high={p[0] for p,v in mountains if (peak([x[1] for x in v],'wind_gusts_10m') or 0)>=70}
        if mountain_high-set(old.get('mountain_high',[])): send('⚠️ '+name+' | горы: порывы от 70 км/ч: '+located_names(cfg,mountain_high,True))
        if len(mountains)==len(cfg.get('mountains',[])): old['mountain_high']=sorted(mountain_high)
        try:
            data,airport=island(name,cfg,now); ranked=summarize(data,HOURS,now)
            if not ranked: raise ValueError('No sufficient coastal data')
            high={n for s,n,h in ranked if s>=80}; future={n for s,n,h in summarize(data,120,now) if s>=80}
            if high-set(old.get('high',[])): send('⚠️ '+name+' | сильное модельное волнение: '+located_names(cfg,high))
            if future-set(old.get('future',[])): send('⚠️ '+name+' | в ближайшие 5 суток возможно сильное волнение: '+located_names(cfg,future))
            if due or (tide_only and name==focus):
                try: tide_path,tide_text=tides_plot(name,cfg,data,now)
                except Exception as e: print('Tides',type(e).__name__); tide_path=None; tide_text='Приливы: НЕТ ДАННЫХ'
                if tide_only and not due: send(tide_text,tide_path,keyboard=True)
            if due:
                msg=compact_report(name,cfg,data,airport,mountains,ranked,alerts,warning_error,tide_text,now)
                try:
                    map_path=island_map(name,cfg,data,mountains,now)
                    photo=combine_images(map_path,tide_path)
                    send(msg,photo,keyboard=True)
                except Exception as e:
                    print('Map or photo:',type(e).__name__,str(e)); send(msg+'\nКарта: НЕТ ДАННЫХ',keyboard=True)
                old['slot']=slot
            old.update(high=sorted(high),future=sorted(future),marine_error=False)
        except Exception as e:
            print(name,type(e).__name__,str(e),file=sys.stderr)
            if due or not old.get('marine_error'): send('⚠️ '+name+' | прогноз недоступен')
            old['marine_error']=True
        state[name]=old
    if '--dry-run' not in sys.argv: STATE.write_text(json.dumps(state,ensure_ascii=False,indent=2))
if __name__=='__main__': main()
