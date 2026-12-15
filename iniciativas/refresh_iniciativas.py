#!/usr/bin/env python3
"""
refresh_iniciativas.py — Actualiza las métricas de impacto del dashboard Iniciativas y las publica en GitHub
(rama tablero-live, carpeta iniciativas/).

Corre desde tablero-live/iniciativas/. Trae los datos del datalake, actualiza data.json["impact"], hace commit y push;
el HTML se genera acá mismo (build_html.py) y se publica junto con data.json; el Apps Script lo sirve.

NO toca data.json["initiatives"]: esa lista la mantiene la rutina que lee la bitácora de Slack.

Uso: .venv\\Scripts\\python.exe tablero-live/iniciativas/refresh_iniciativas.py [--no-push] [--no-git]
  --no-push  hace el commit local pero no publica
  --no-git   solo actualiza data.json y regenera el HTML local (sin pull/commit/push)
"""

import argparse
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent          # .../tribu-b2b-dana/tablero-live/iniciativas
REPO = HERE.parent                              # .../tribu-b2b-dana/tablero-live (worktree)
ROOT = REPO.parent                              # .../tribu-b2b-dana (.env, skills/)
DATA = HERE / 'data.json'
REMOTE, BRANCH = 'personal', 'tablero-live'

CHANNELS = "('hoteldo-html-platinum','hoteldo-html-gold','hoteldo-html-silver','hoteldo-html-classic')"

# ── Link de pago en hoteles non ref: prendido escalonado ───────────────────────────────────────────
LDP_COUNTRIES = ['MX', 'AR', 'CL', 'BR', 'CO', 'PE', 'US']
LDP_LAUNCH = {'MX': '2026-09-29', 'AR': '2026-10-13', 'CL': '2026-10-13', 'BR': '2026-10-19', 'CO': '2026-10-19', 'PE': '2026-10-19', 'US': '2026-11-11'}
LDP_FROM = min(LDP_LAUNCH.values())
# Link de pago NUEVO (KPIs, tabla por país, evolución del share) = hoteles NO reembolsables con medio de pago REMOTE y penalidad futura al reservar
# (fut), desde el lanzamiento de cada país. El link pre-booking previo (REMOTE con penalidad ya vigente, 1 hora para pagar) NO cuenta como impacto.
# Se excluyen agencias con "test" en el nombre.

_LD_CASE = "case c " + " ".join(f"when '{c}' then date '{d}'" for c, d in LDP_LAUNCH.items()) + " end"
_IN = ",".join(f"'{c}'" for c in LDP_COUNTRIES)

_BASE = f"""
b as (
  select bi.creation_date d, bi.country_code c, bi.partner_id p, bi.agency_name an, bi.transaction_code r,
         bi.transaction_status st, bi.gb, product.refundable rf, product.payment_methods pm,
         coalesce(product.penalty_start_date >= bi.creation_date, false) fut
  from analytics.bi_sales_fact_sales_recognition bi
  left join lake.channels_bo_product product on bi.origin_product_id = product.transaction_id
  where bi.channel in {CHANNELS}
    and bi.creation_date >= date '{LDP_FROM}' and bi.partition_period >= '{LDP_FROM[:7]}'
    and bi.product = 'Hoteles' and bi.country_code in ({_IN})
    and lower(coalesce(bi.agency_name,'')) not like '%test%'),
k as (select *, {_LD_CASE} ld from b)
"""

Q_LDP_DAILY = f"""
with {_BASE},
z as (select *, case when rf=false and pm like '%REMOTE%' and fut and d>=ld then 'L' when rf=false then 'N' when rf=true then 'R' else 'X' end cls
      from k where st='Confirmado')
select cast(d as varchar) d, c,
 round(sum(case when cls='R' then gb end)) ref, round(sum(case when cls='N' then gb end)) non, round(sum(case when cls='L' then gb end)) link,
 round(sum(case when cls='X' then gb end)) sd, round(sum(case when d>=ld then gb end)) scope,
 count(distinct case when cls='L' then r end) nl,
 round(sum(case when d>=ld and rf=false then gb end)) scope_nr
from z group by d, c order by d, c
"""

Q_LDP_COUNTRY = f"""
with {_BASE},
s as (select * from k where d>=ld),
l as (select * from s where rf=false and pm like '%REMOTE%' and fut),
pa as (select c, p, count(distinct r) n from l where st='Confirmado' group by c, p),
pt as (select p, count(distinct r) n from l where st='Confirmado' group by p)
select c, cast(max(ld) as varchar) ld,
 count(distinct case when st='Confirmado' then r end) nl, round(sum(case when st='Confirmado' then gb end)) gl,
 count(distinct case when st='Confirmado' then p end) ag, count(distinct case when st='Cancelado' then r end) nc, round(sum(case when st='Cancelado' then gb end)) gc,
 (select count(*) from pa where pa.c=l.c and pa.n>=2) rep
from l group by c
union all select 'ALL','',count(distinct case when st='Confirmado' then r end), round(sum(case when st='Confirmado' then gb end)), count(distinct case when st='Confirmado' then p end),
 count(distinct case when st='Cancelado' then r end), round(sum(case when st='Cancelado' then gb end)), (select count(*) from pt where n>=2) from l
union all select 'TOT','',count(distinct case when st='Confirmado' then r end), round(sum(case when st='Confirmado' then gb end)), count(distinct case when st='Confirmado' then p end),
 count(distinct case when st='Cancelado' then r end), round(sum(case when st='Cancelado' then gb end)), 0 from s
"""

Q_LDP_TOTALS = f"""
with {_BASE}
select c, round(sum(gb)) gt, count(distinct r) nt, count(distinct p) agt from k where d>=ld and st='Confirmado' and rf=false group by c
union all select 'ALL', round(sum(gb)), count(distinct r), count(distinct p) from k where d>=ld and st='Confirmado' and rf=false
"""

Q_LDP_TOP = f"""
with {_BASE},
t as (select p, max(an) an, max(c) c, count(distinct r) n, round(sum(gb)) g from k
      where d>=ld and st='Confirmado' and rf=false and pm like '%REMOTE%' and fut group by p)
select p, an, c, n, g from t order by g desc limit 10
"""

# Mix de medios de pago del GB non ref (canibalización), en bloques de 7 días contados desde el día de prendida de cada país.
# Bloque 0 = días 0-6 desde la prendida, 1 = días 7-13, etc. Los bloques -4..-1 son las 4 semanas previas (solo referencia).
# Link de pago nuevo = payment_methods con REMOTE y penalidad futura al reservar; link pre-booking (previo) = REMOTE con penalidad ya vigente
# (el link de 1 hora que ya existía en hoteles con ventana chica). Criterio a validar con Producto.
LDP_MIX_PRE = 4
LDP_MIX_FROM = (min(date.fromisoformat(v) for v in LDP_LAUNCH.values()) - timedelta(days=7 * LDP_MIX_PRE)).isoformat()
Q_LDP_MIX = f"""
select cast(bi.creation_date as varchar) d, bi.country_code c,
 case when product.payment_methods like '%REMOTE%' and product.penalty_start_date >= bi.creation_date then 'Link de pago (nuevo)'
      when product.payment_methods like '%REMOTE%' then 'Link pre-booking (previo)'
      when product.payment_methods like '%AGENCY_ACCOUNT%' then 'Cuenta corriente'
      when product.payment_methods like '%WALLET%' then 'HDO pay'
      when product.payment_methods like '%DEFERRED_PAYMENT%' then 'Pago diferido'
      when product.payment_methods like '%DEFERRED%' then 'Gestor de pagos'
      when product.payment_methods like '%CASH%' then 'Cash'
      when product.payment_methods like '%DEBIT%' then 'Débito'
      when product.payment_methods like '%CREDIT%' then 'Tarjeta crédito'
      else 'Otros' end g,
 count(distinct bi.transaction_code) n, round(sum(bi.gb)) gb
from analytics.bi_sales_fact_sales_recognition bi
left join lake.channels_bo_product product on bi.origin_product_id = product.transaction_id
where bi.channel in {CHANNELS}
  and bi.creation_date >= date '{LDP_MIX_FROM}' and bi.partition_period >= '{LDP_MIX_FROM[:7]}'
  and bi.product = 'Hoteles' and bi.country_code in ({_IN})
  and bi.transaction_status = 'Confirmado' and product.refundable = false
  and lower(coalesce(bi.agency_name,'')) not like '%test%'
group by 1, 2, 3
"""


def mix_blocks(rows, today):
    """Agrupa el mix diario en bloques de 7 días desde la prendida de cada país; solo bloques completos."""
    acc = {}
    for d, c, g, n, gb in rows:
        launch = date.fromisoformat(LDP_LAUNCH[c])
        b = (date.fromisoformat(d) - launch).days // 7
        if b < -LDP_MIX_PRE or launch + timedelta(days=7 * (b + 1)) > today:
            continue   # fuera de la ventana o bloque incompleto
        a = acc.setdefault((c, b, g), [0, 0.0])
        a[0] += int(n)
        a[1] += float(gb) if gb is not None else 0.0
    return [[c, b, g, v[0], num(round(v[1]))] for (c, b, g), v in sorted(acc.items())]


# ── Contrafactual: proyección lineal de la tendencia previa ────────────────────────────────────────
# Serie: GB semanal de hoteles (todas las tarifas) en bloques de 7 días desde la prendida de cada país.
#  'nonref' = GB de hoteles NO reembolsables, con todos los medios de pago (la venta que el link de pago puede hacer crecer).
#  'total'  = GB total de hoteles (reembolsables + no reembolsables), para ver si el crecimiento es neto o es migración desde reembolsables.
# Se ajusta una recta (OLS) a las N semanas previas a la prendida y se proyecta hacia adelante; la diferencia contra el real es el crecimiento
# atribuible a la iniciativa. La banda es el intervalo de predicción del 80%.
CF_WINDOWS = (8, 12, 16)
CF_MAIN = 12
CF_FROM = (min(date.fromisoformat(v) for v in LDP_LAUNCH.values()) - timedelta(days=7 * max(CF_WINDOWS))).isoformat()
_T80 = {6: 1.440, 7: 1.415, 8: 1.397, 9: 1.383, 10: 1.372, 11: 1.363, 12: 1.356, 13: 1.350, 14: 1.345}   # t(0.90, gl)
Q_CF_DAILY = f"""
select cast(bi.creation_date as varchar) d, bi.country_code c,
 round(sum(case when product.refundable = false then bi.gb end)) gl, round(sum(bi.gb)) gt
from analytics.bi_sales_fact_sales_recognition bi
left join lake.channels_bo_product product on bi.origin_product_id = product.transaction_id
where bi.channel in {CHANNELS}
  and bi.creation_date >= date '{CF_FROM}' and bi.partition_period >= '{CF_FROM[:7]}'
  and bi.product = 'Hoteles' and bi.country_code in ({_IN})
  and bi.transaction_status = 'Confirmado'
  and lower(coalesce(bi.agency_name,'')) not like '%test%'
group by 1, 2
"""


def _ols(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - b * mx
    res = sum((y - (a + b * x)) ** 2 for x, y in zip(xs, ys))
    sd = (res / (n - 2)) ** 0.5
    return a, b, sd, mx, sxx, n


def build_cf(rows, today):
    blocks = {}   # (país, bloque) -> [gl, gt]
    for d, c, gl, gt in rows:
        launch = date.fromisoformat(LDP_LAUNCH[c])
        b = (date.fromisoformat(d) - launch).days // 7
        if launch + timedelta(days=7 * (b + 1)) > today:
            continue   # bloque incompleto
        a = blocks.setdefault((c, b), [0.0, 0.0, 0.0])
        a[0] += float(gl) if gl is not None else 0.0
        a[1] += float(gt) if gt is not None else 0.0
        a[2] = a[1] - a[0]   # reembolsable = total - non ref
    out = {'w': CF_MAIN, 'sens': list(CF_WINDOWS), 'm': {}}
    for mi, mname in enumerate(('nonref', 'total', 'ref')):
        res = {}
        for c in LDP_COUNTRIES:
            bmax = max((b for (cc, b) in blocks if cc == c), default=-1)
            if bmax < 0:
                continue
            val = lambda b: blocks.get((c, b), [0.0, 0.0, 0.0])[mi]
            sens, rows_out = {}, []
            for w in CF_WINDOWS:
                xs = list(range(-w, 0))
                a, bb, sd, mx, sxx, n = _ols(xs, [val(x) for x in xs])
                inc = sum(val(b) - (a + bb * b) for b in range(0, bmax + 1))
                sens[str(w)] = round(inc)
                if w != CF_MAIN:
                    continue
                t = _T80.get(n - 2, 1.372)
                for b in range(-w, bmax + 1):
                    fit = a + bb * b
                    half = t * sd * (1 + 1 / n + (b - mx) ** 2 / sxx) ** 0.5 if b >= 0 else 0
                    rows_out.append([b, round(val(b)), round(fit), round(max(0, fit - half)), round(fit + half)])
            res[c] = {'rows': rows_out, 'sens': sens}
        out['m'][mname] = res
    return out


# ── Combinaciones de MDP con HDO pay: prendido escalonado ──────────────────────────────────────────
# HDO pay = reserva cobrada con 2+ medios en el scheduler y al menos uno es DWALLET (query de Metabase 175574).
# Denominador = todas las reservas confirmadas del canal HTML (todos los productos), desde el lanzamiento de cada país.
HDO_LAUNCH = {'AR': '2026-10-26', 'CL': '2026-10-26', 'CO': '2026-10-26', 'MX': '2026-10-26', 'BR': '2026-10-29', 'PE': '2026-10-29'}
HDO_FROM = min(HDO_LAUNCH.values())
_HDO_LD = "case mdp.country_code " + " ".join(f"when '{c}' then date '{d}'" for c, d in HDO_LAUNCH.items()) + " end"
_HDO_IN = ",".join(f"'{c}'" for c in HDO_LAUNCH)

_HDO_BASE = f"""
sch as (
  select sc_ps.transaction_id
  from raw.scheduler_confirmed_payment_schedule sc_ps
  join raw.scheduler_confirmed_payment_intention sc_pi on sc_ps.id = sc_pi.payment_schedule_id
  join raw.scheduler_confirmed_collection sc on sc.payment_intention_id = sc_pi.id
  join data.lake.chewie_collection cc on sc.collectionId = cc.cobra_id
  join data.lake.chewie_reservation r on r.oid = cc.reservation_id
  where r.last_version = true and sc_pi.status = 'COLLECTED' and sc_ps.status = 'CLOSED'
    and r.channel in {CHANNELS} and sc_ps.created_at >= timestamp '{HDO_FROM}'
  group by sc_ps.transaction_id
  having count(distinct cc.channel_id) >= 2 and sum(case when cc.channel_id = 'DWALLET' then 1 else 0 end) > 0),
b as (
  select mdp.reservation_date d, mdp.country_code c, tr.transaction_code r, tr.partner_data_id p, mdp.gross_booking gb,
         case when sch.transaction_id is not null then 1 else 0 end w
  from analytics.prd_payment_methods_fact mdp
  join analytics.bi_transactional_fact_transactions tr on tr.transaction_code = mdp.transaction_code
       and tr.reservation_year_month >= date '{HDO_FROM[:7]}-01'
  left join sch on sch.transaction_id = cast(tr.transaction_code as varchar)
  where mdp.reservation_year_month >= date '{HDO_FROM[:7]}-01' and mdp.is_confirmed_flg = 1
    and tr.channel in {CHANNELS} and mdp.country_code in ({_HDO_IN})
    and mdp.reservation_date >= {_HDO_LD}
    and lower(coalesce(tr.agency_fantasy_name,'')) not like '%test%')
"""

# Serie diaria con 2 meses previos a la primera prendida (para ver cómo era antes). Los KPIs y la tabla por país se calculan solo desde la prendida de cada país.
HDO_PRE_FROM = (date.fromisoformat(HDO_FROM) - timedelta(days=60)).isoformat()
_HDO_BASE_D = (_HDO_BASE.replace(f"timestamp '{HDO_FROM}'", f"timestamp '{HDO_PRE_FROM}'")
               .replace(f"date '{HDO_FROM[:7]}-01'", f"date '{HDO_PRE_FROM[:7]}-01'")
               .replace(f"mdp.reservation_date >= {_HDO_LD}", f"mdp.reservation_date >= date '{HDO_PRE_FROM}'"))

Q_HDO_DAILY = f"""
with {_HDO_BASE_D}
select cast(d as varchar) d, c, count(distinct case when w=1 then r end) nw, round(sum(case when w=1 then gb end)) gw,
       count(distinct r) nt, round(sum(gb)) gt
from b group by d, c order by d, c
"""

Q_HDO_TOT = f"""
with {_HDO_BASE}
select c, count(distinct case when w=1 then p end) agw, count(distinct p) agt from b group by c
union all select 'ALL', count(distinct case when w=1 then p end), count(distinct p) from b
"""

# Con qué se combina el wallet: medios (channel_id del cobro) distintos de DWALLET en cada reserva HDO pay.
Q_HDO_PART = f"""
with sch as (
  select sc_ps.transaction_id,
         array_join(array_sort(filter(array_agg(distinct cc.channel_id), x -> x <> 'DWALLET')), '+') partner
  from raw.scheduler_confirmed_payment_schedule sc_ps
  join raw.scheduler_confirmed_payment_intention sc_pi on sc_ps.id = sc_pi.payment_schedule_id
  join raw.scheduler_confirmed_collection sc on sc.payment_intention_id = sc_pi.id
  join data.lake.chewie_collection cc on sc.collectionId = cc.cobra_id
  join data.lake.chewie_reservation r on r.oid = cc.reservation_id
  where r.last_version = true and sc_pi.status = 'COLLECTED' and sc_ps.status = 'CLOSED'
    and r.channel in {CHANNELS} and sc_ps.created_at >= timestamp '{HDO_FROM}'
  group by sc_ps.transaction_id
  having count(distinct cc.channel_id) >= 2 and sum(case when cc.channel_id = 'DWALLET' then 1 else 0 end) > 0)
select mdp.country_code c, sch.partner, count(distinct tr.transaction_code) n, round(sum(mdp.gross_booking)) gb
from analytics.prd_payment_methods_fact mdp
join analytics.bi_transactional_fact_transactions tr on tr.transaction_code = mdp.transaction_code
     and tr.reservation_year_month >= date '{HDO_FROM[:7]}-01'
join sch on sch.transaction_id = cast(tr.transaction_code as varchar)
where mdp.reservation_year_month >= date '{HDO_FROM[:7]}-01' and mdp.is_confirmed_flg = 1
  and tr.channel in {CHANNELS} and mdp.country_code in ({_HDO_IN})
  and mdp.reservation_date >= {_HDO_LD}
  and lower(coalesce(tr.agency_fantasy_name,'')) not like '%test%'
group by 1, 2
"""

# ── Pago diferido AR ───────────────────────────────────────────────────────────────────────────────
PD_LAUNCH = '2026-10-19'
Q_PD_DAILY = f"""
select cast(bi.creation_date as varchar) d, count(distinct bi.transaction_code) n, round(sum(bi.gb), 2) gb
from analytics.bi_sales_fact_sales_recognition bi
where bi.channel in {CHANNELS} and bi.creation_date >= date '{PD_LAUNCH}' and bi.partition_period >= '{PD_LAUNCH[:7]}'
  and bi.country_code = 'AR' and bi.transaction_status = 'Confirmado'
group by 1 order by 1
"""


# Incrementalidad de Pago diferido AR con la venta de paquetes (flujo FLIGHT_HOTEL de chewie = paquete).
# Se proyecta con una recta la venta semanal de paquetes de cada país en las semanas previas a la prendida de AR y se compara contra lo real.
# AR es el país tratado; el resto es el control (el pago diferido en USD solo se prendió en AR).
PKG_COUNTRIES = ['AR', 'BR', 'MX', 'CL', 'CO', 'PE']
PKG_FROM = (date.fromisoformat(PD_LAUNCH) - timedelta(days=7 * 16)).isoformat()
Q_PKG_DAILY = f"""
select cast(bi.creation_date as varchar) d, bi.country_code c,
 round(sum(bi.gb)) gb, count(distinct bi.transaction_code) n,
 round(sum(case when product.payment_methods = 'DEFERRED_PAYMENT' then bi.gb end)) gb_pd,
 count(distinct case when product.payment_methods = 'DEFERRED_PAYMENT' then bi.transaction_code end) n_pd
from analytics.bi_sales_fact_sales_recognition bi
left join data.lake.chewie_reservation c on cast(bi.transaction_code as varchar) = c.id and c.last_version = true
left join lake.channels_bo_product product on bi.origin_product_id = product.transaction_id
where bi.channel in {CHANNELS}
  and bi.creation_date >= date '{PKG_FROM}' and bi.partition_period >= '{PKG_FROM[:7]}'
  and bi.transaction_status = 'Confirmado' and c.shopping_flow_source = 'FLIGHT_HOTEL'
  and bi.country_code in ({",".join("'" + x + "'" for x in PKG_COUNTRIES)})
  and lower(coalesce(bi.agency_name,'')) not like '%test%'
group by 1, 2
"""


def build_pkg(rows, today):
    launch = date.fromisoformat(PD_LAUNCH)
    blocks, tot = {}, {c: [0.0, 0, 0.0, 0] for c in PKG_COUNTRIES}   # tot: GB, reservas, GB pago diferido, reservas pago diferido (desde la prendida)
    for d, c, gb, n, gbp, np_ in rows:
        dd = date.fromisoformat(d)
        gb, gbp = (float(gb) if gb is not None else 0.0), (float(gbp) if gbp is not None else 0.0)
        if dd >= launch:
            t = tot[c]
            t[0] += gb; t[1] += int(n); t[2] += gbp; t[3] += int(np_ or 0)
        b = (dd - launch).days // 7
        if launch + timedelta(days=7 * (b + 1)) > today:
            continue
        a = blocks.setdefault((c, b), [0.0, 0.0])
        a[0] += gb; a[1] += int(n)
    out = {'launch': PD_LAUNCH, 'w': CF_MAIN, 'sens': list(CF_WINDOWS), 'c': {}, 'tot': {c: [round(v) for v in t] for c, t in tot.items()}}
    for c in PKG_COUNTRIES:
        bmax = max((b for (cc, b) in blocks if cc == c), default=-1)
        if bmax < 0:
            continue
        val = lambda b: blocks.get((c, b), [0.0, 0.0])[0]
        sens, rows_out = {}, []
        for w in CF_WINDOWS:
            xs = list(range(-w, 0))
            a, bb, sd, mx, sxx, n = _ols(xs, [val(x) for x in xs])
            sens[str(w)] = round(sum(val(b) - (a + bb * b) for b in range(0, bmax + 1)))
            if w != CF_MAIN:
                continue
            t = _T80.get(n - 2, 1.372)
            for b in range(-w, bmax + 1):
                fit = a + bb * b
                half = t * sd * (1 + 1 / n + (b - mx) ** 2 / sxx) ** 0.5 if b >= 0 else 0
                rows_out.append([b, round(val(b)), round(fit), round(max(0, fit - half)), round(fit + half)])
        out['c'][c] = {'rows': rows_out, 'sens': sens}
    return out


# Grilla de tarifas en vuelos (prendida 12/11 en AR, BR, CL, CO, MX, PE): GB de vuelos standalone, antes y después.
# flujo FLIGHT = vuelo solo; flujo CART = vuelo comprado desde el carrito (se muestra aparte para poder sumarlo).
GV_LAUNCH = '2026-11-12'
GV_COUNTRIES = ['AR', 'BR', 'CL', 'CO', 'MX', 'PE']
GV_FROM = (date.fromisoformat(GV_LAUNCH) - timedelta(days=7 * 10)).isoformat()
Q_GV_DAILY = f"""
select cast(bi.creation_date as varchar) d, bi.country_code c,
 round(sum(case when c2.shopping_flow_source = 'FLIGHT' then bi.gb end)) gb_f,
 count(distinct case when c2.shopping_flow_source = 'FLIGHT' then bi.transaction_code end) n_f,
 round(sum(case when c2.shopping_flow_source = 'CART' then bi.gb end)) gb_c,
 count(distinct case when c2.shopping_flow_source = 'CART' then bi.transaction_code end) n_c
from analytics.bi_sales_fact_sales_recognition bi
left join data.lake.chewie_reservation c2 on cast(bi.transaction_code as varchar) = c2.id and c2.last_version = true
where bi.channel in {CHANNELS}
  and bi.creation_date >= date '{GV_FROM}' and bi.partition_period >= '{GV_FROM[:7]}'
  and bi.transaction_status = 'Confirmado' and bi.product = 'Vuelos'
  and c2.shopping_flow_source in ('FLIGHT', 'CART')
  and bi.country_code in ({",".join("'" + x + "'" for x in GV_COUNTRIES)})
  and lower(coalesce(bi.agency_name,'')) not like '%test%'
group by 1, 2
"""


# CTR de la grilla de tarifas (calendarPricesMatrix): sobre visitas únicas (bi_web_traffic.visit) en las que se mostró la grilla en la búsqueda de vuelos.
# Se cuenta cada visita una vez por período y país (por eso hay una query por granularidad: los únicos no se suman entre días).
GV_CTR_PER = {'d': "split_part(fe.datetime,'T',1)", 'w': "cast(date_trunc('week', date(split_part(fe.datetime,'T',1))) as varchar)",
              'm': "substr(fe.datetime,1,7)", 't': "'total'"}


def q_gv_ctr(per):
    return f"""
with b as (
  select pageview_id, visit from data.lake.bi_web_traffic
  where product='FLIGHTS' and flow='SEARCH' and date>='{GV_LAUNCH}' and ispageview=1 and flg_detalle_cp=0 and is_bot=0
    and channel in {CHANNELS}),
ev as (
  select {per} p, fe.event.cc c, b.visit u, fe.event.type t, fe.event.code k
  from data.sot.flights_events fe join b on fe.event.pageview_id=b.pageview_id
  where fe.datetime>='{GV_LAUNCH}' and fe.event.fl='search' and fe.event.type in ('show','click')
    and fe.event.code in ('calendarPricesMatrix','calendarPricesMatrixTab','calendarPricesMatrixCheapestTab')
    and fe.event.cc in ({",".join("'" + x + "'" for x in GV_COUNTRIES)}) and fe.event.ft in ('ONEWAY','ROUNDTRIP')),
u as (
  select p, c, u,
   max(case when t='show' and k='calendarPricesMatrix' then 1 else 0 end) s,
   max(case when t='click' and k='calendarPricesMatrix' then 1 else 0 end) ct,
   max(case when t='click' and k='calendarPricesMatrixTab' then 1 else 0 end) ca,
   max(case when t='click' and k='calendarPricesMatrixCheapestTab' then 1 else 0 end) cc
  from ev group by 1, 2, 3)
select p, c, sum(s) shows, sum(ct) c_tab, sum(ca) c_any, sum(cc) c_cheap
from u where s = 1 group by 1, 2 order by 1, 2
"""


def q_gv_conv(today):
    # Conversión de vuelos: búsquedas, checkout y reservas de Vuelos (analytics.b2b_fact_html_conversion), canal HTML, por día y país
    t = (today - timedelta(days=1)).isoformat()
    return f"""
select cast(event_date as varchar) d, country c, sum(flow_search_count) b, sum(flow_checkout_count) ck, sum(booking) k
from data.analytics.b2b_fact_html_conversion
where event_date >= date '{GV_FROM}' and event_date <= date '{t}' and product_sale = 'Vuelos' and channel in {CHANNELS}
  and country in ({",".join("'" + x + "'" for x in GV_COUNTRIES)})
group by 1, 2 order by 1, 2
"""


def build_gv(cfg_old, r, today):
    # daily: [fecha, país, GB vuelo, reservas vuelo, GB carrito, reservas carrito]
    daily = [[row[0], row[1]] + [num(float(x)) if x is not None else 0 for x in row[2:]] for row in r['gv_daily']]
    cfg = dict(cfg_old)
    cfg.update(kind='gv', title=cfg_old.get('title', 'Grilla de tarifas y opciones rápidas en vuelos'), launch=GV_LAUNCH,
               asof=today.isoformat(), partial=(today + timedelta(days=1)).isoformat(), countries=GV_COUNTRIES, daily=daily,
               conv=[[str(x[0]), x[1]] + [num(float(v)) if v is not None else 0 for v in x[2:]] for x in r['gv_conv']],
               ctr={g: [[str(x[0]), x[1]] + [num(v) for v in x[2:]] for x in r['gv_ctr_' + g]] for g in GV_CTR_PER})   # [período, país, usuarios con grilla, clic tab, clic celda, clic más barata]
    return cfg

# ── Promesa de pago: ¿movió la aguja? Se mira TODA la venta del canal HTML, por producto ──
# Fuente: bi_sales_fact_sales_recognition (venta por línea de producto) + chewie_deferred_condition (reason PROMISE-B2B = la reserva se hizo con promesa).
# Estados: C = Confirmado, A = Activo (reservada, sin pagar), X = Cancelado. Ventana: N días desde la prendida (completos) contra los N días previos.
# Grupos de producto: AU Autos, TR Traslados, AS Asistencia, AC Actividades (Excursiones + Espectáculos) = productos nuevos con promesa desde el 13/10;
# HO Hoteles y AL Alquileres (la promesa ya existía); VU Vuelos, PQ Parques, SA Seguros de autos y OT otros = sin promesa (grupo de control).
PP_LAUNCH = '2026-10-13'
_PP_G = ("case when bi.product = 'Hoteles' then 'HO' when bi.product = 'Alquileres' then 'AL' when bi.product = 'Autos' then 'AU' "
         "when bi.product = 'Traslados' then 'TR' when bi.product = 'Asistencia al viajero' then 'AS' when bi.product in ('Excursiones','Espectáculos') then 'AC' "
         "when bi.product = 'Vuelos' then 'VU' when bi.product in ('Disney','Universal','SeaWorld','Busch Gardens') then 'PQ' "
         "when bi.product = 'Seguros de Autos' then 'SA' else 'OT' end")


def pp_window(today):
    n = (today - date.fromisoformat(PP_LAUNCH)).days
    return n, (date.fromisoformat(PP_LAUNCH) - timedelta(days=n)).isoformat()


def _pp_t(today):
    n, pre_from = pp_window(today)
    return f"""
pm as (
  select c2.id tc from data.lake.chewie_reservation c2
  join data.lake.chewie_deferred_condition dc on dc.reservation_id = c2.oid and dc.reason = 'PROMISE-B2B'
  where c2.last_version = true and c2.channel like 'hoteldo%' and c2.date >= date '{pre_from}'
  group by c2.id),
b as (
  select bi.creation_date d, bi.country_code c, bi.partner_id p, bi.transaction_code tx, {_PP_G} g,
         case bi.transaction_status when 'Confirmado' then 'C' when 'Activo' then 'A' when 'Cancelado' then 'X' end st, bi.gb gb,
         case when pm.tc is not null then 1 else 0 end prom, bp.payment_methods pmt, bp.cancellation_reason cr
  from analytics.bi_sales_fact_sales_recognition bi
  left join pm on pm.tc = cast(bi.transaction_code as varchar)
  left join lake.channels_bo_product bp on bi.origin_product_id = bp.transaction_id
  where bi.channel in {CHANNELS}
    and bi.creation_date >= date '{pre_from}' and bi.creation_date < date '{today.isoformat()}' and bi.partition_period >= '{pre_from[:7]}'
    and lower(coalesce(bi.agency_name,'')) not like '%test%'),
v as (select *, case when g in ('AU','TR','AS','AC') then 1 else 0 end nw from b where st is not null and (prom = 1 or st in ('C','A') or g in ('AU','TR','AS','AC')))"""


def q_pp(today, body):
    return f"with {_pp_t(today).strip()}\n{body}"


# a: venta por día, país, grupo de producto, estado y si usó promesa (TT = todos los productos, reservas únicas). Sin promesa se guardan confirmadas y activas (y las canceladas solo de productos nuevos).
def q_pp_a(today):
    return q_pp(today, """
select cast(d as varchar) d, c, g, st, prom, count(distinct tx) n, round(sum(gb)) gb from v group by 1, 2, 3, 4, 5
union all
select cast(d as varchar) d, c, 'TT' g, st, prom, count(distinct tx) n, round(sum(gb)) gb from v group by 1, 2, 4, 5""")


# m: mix de medio de pago de las reservas confirmadas en productos nuevos (la promesa se separa por la condición diferida, porque al pagarse deja de figurar como medio)
def q_pp_m(today):
    return q_pp(today, """
select cast(d as varchar) d, c,
 case when prom = 1 then 'Promesa de pago' when pmt like '%REMOTE%' then 'Link de pago' when pmt like '%CREDIT_CARD%' then 'Tarjeta crédito'
      when pmt like '%DEBIT%' then 'Tarjeta débito' when pmt = 'CASH' then 'Efectivo' when pmt = 'AGENCY_ACCOUNT' then 'Cuenta de la agencia'
      when pmt = 'WALLET' then 'Wallet' when pmt like 'DEFERRED%' then 'Diferido / gestor' else 'Otros' end m,
 count(distinct tx) n, round(sum(gb)) gb
from v where st = 'C' and nw = 1 group by 1, 2, 3""")


# x: motivos de cancelación de las reservas canceladas con promesa (NU = productos nuevos, HO = hoteles y alquileres)
def q_pp_x(today):
    return q_pp(today, """
select cast(d as varchar) d, c, case when nw = 1 then 'NU' when g in ('HO','AL') then 'HO' else 'OT' end g2,
 case when cr = 'AGENCY_CANCELED' then 'Cancela la agencia' when cr like 'TIMEOUT%' then 'Vence sin pago' when cr = 'BOOKING_ERROR' then 'Error de reserva' else 'Otros' end r,
 count(distinct tx) n
from v where st = 'X' and prom = 1 group by 1, 2, 3, 4""")


# ctl: una fila por agencia con compras confirmadas en productos nuevos (prueba tratadas vs control)
def q_pp_ctl(today):
    return q_pp(today, f"""
select p, max(c) c,
 count(distinct case when st = 'C' and nw = 1 and d < date '{PP_LAUNCH}' then tx end) pre_n, round(sum(case when st = 'C' and nw = 1 and d < date '{PP_LAUNCH}' then gb end)) pre_gb,
 count(distinct case when st = 'C' and nw = 1 and d >= date '{PP_LAUNCH}' then tx end) post_n, round(sum(case when st = 'C' and nw = 1 and d >= date '{PP_LAUNCH}' then gb end)) post_gb,
 count(distinct case when st in ('C','A') and nw = 1 and prom = 1 and d >= date '{PP_LAUNCH}' then tx end) post_prom,
 count(distinct case when st = 'C' and nw = 1 and prom = 1 and d >= date '{PP_LAUNCH}' then tx end) post_prom_c
from v group by p having count(distinct case when st = 'C' and nw = 1 then tx end) > 0""")


# ag: una fila por agencia con promesa (A = activas, C = confirmadas; h = hoteles y otros, n = productos nuevos).
# hist = 1 si la agencia ya había usado promesa antes de la ventana de comparación (desde que existe la promesa nativa, feb-2024).
def q_pp_ag(today):
    n, pre_from = pp_window(today)
    hist = f"""
hist as (
  select distinct bi.partner_id p
  from analytics.bi_sales_fact_sales_recognition bi
  join (select c2.id tc from data.lake.chewie_reservation c2
        join data.lake.chewie_deferred_condition dc on dc.reservation_id = c2.oid and dc.reason = 'PROMISE-B2B'
        where c2.last_version = true and c2.channel like 'hoteldo%' and c2.date >= date '2024-01-01' and c2.date < date '{pre_from}'
        group by c2.id) h on h.tc = cast(bi.transaction_code as varchar)
  where bi.channel in {CHANNELS} and bi.creation_date < date '{pre_from}' and bi.partition_period >= '2024-01'
    and lower(coalesce(bi.agency_name,'')) not like '%test%')"""
    body = f"""
select v.p, max(v.c) c,
 count(distinct case when v.prom = 1 and v.nw = 0 and v.d <  date '{PP_LAUNCH}' and v.st = 'A' then v.tx end) pre_h_a,
 count(distinct case when v.prom = 1 and v.nw = 0 and v.d <  date '{PP_LAUNCH}' and v.st = 'C' then v.tx end) pre_h_c,
 count(distinct case when v.prom = 1 and v.nw = 0 and v.d >= date '{PP_LAUNCH}' and v.st = 'A' then v.tx end) post_h_a,
 count(distinct case when v.prom = 1 and v.nw = 0 and v.d >= date '{PP_LAUNCH}' and v.st = 'C' then v.tx end) post_h_c,
 count(distinct case when v.prom = 1 and v.nw = 1 and v.d >= date '{PP_LAUNCH}' and v.st = 'A' then v.tx end) post_n_a,
 count(distinct case when v.prom = 1 and v.nw = 1 and v.d >= date '{PP_LAUNCH}' and v.st = 'C' then v.tx end) post_n_c,
 count(distinct case when v.st = 'C' and v.d < date '{PP_LAUNCH}' then v.tx end) act_pre,
 max(case when h.p is not null then 1 else 0 end) hist_prom
from v left join hist h on h.p = v.p
group by v.p
having count(distinct case when v.prom = 1 and v.st in ('A','C') then v.tx end) > 0"""
    return f"with {_pp_t(today).strip()},{hist}\n{body}"


# agw: agencias únicas con promesa por bloque de 7 días contado desde la prendida
def q_pp_agw(today):
    return q_pp(today, f"""
select cast(floor(date_diff('day', date '{PP_LAUNCH}', d) / 7.0) as integer) w,
 count(distinct case when st in ('A','C') then p end) ag_ac, count(distinct case when st = 'C' then p end) ag_c
from v where prom = 1 group by 1 order by 1""")


def build_pp(cfg_old, r, today):
    n, pre_from = pp_window(today)
    fl = lambda v: num(float(v)) if v is not None else 0   # los sum() de Trino vuelven como texto
    A = [[str(x[0]), x[1], x[2], x[3], num(x[4]), num(x[5]), fl(x[6])] for x in r['pp_a']]   # [fecha, país, grupo, estado, promesa, reservas, GB]
    tot = {}
    for x in A:
        if x[2] == 'TT' and x[3] == 'C':
            tot[x[1]] = tot.get(x[1], 0) + x[6]
    countries = [c for c, _ in sorted(tot.items(), key=lambda kv: -kv[1]) if c]
    cfg = dict(cfg_old)
    for k in ('daily', 'from_'):
        cfg.pop(k, None)
    cfg.update(kind='pp', title='Promesa de pago (todos los productos)', launch=PP_LAUNCH, pre_from=pre_from, n=n,
               asof=today.isoformat(), partial=(today + timedelta(days=1)).isoformat(), countries=countries, a=A,
               mix=[[str(x[0]), x[1], x[2], num(x[3]), fl(x[4])] for x in r['pp_m']],
               canc=[[str(x[0]), x[1], x[2], x[3], num(x[4])] for x in r['pp_x']],
               ctl=[[str(x[0]), x[1], num(x[2]), fl(x[3]), num(x[4]), fl(x[5]), num(x[6]), num(x[7])] for x in r['pp_ctl']])
    # ag.rows: [agencia, país, pre_h_a, pre_h_c, post_h_a, post_h_c, post_n_a, post_n_c, ventas confirmadas en el pre, usó promesa antes de la ventana (1/0)]
    cfg['ag'] = dict(n=n, pre_from=pre_from, rows=[[str(x[0]), x[1]] + [num(v) for v in x[2:]] for x in r['pp_ag']],
                     weeks=[[num(x[0]), num(x[1]), num(x[2])] for x in r['pp_agw']])
    return cfg


def num(v):
    if v is None:
        return 0
    if isinstance(v, Decimal):
        v = float(v)
    return int(v) if isinstance(v, float) and v == int(v) else v


def git(*args):
    r = subprocess.run(['git', '-C', str(REPO), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout.strip()


def fetch_all():
    sys.path.insert(0, str(ROOT / 'skills' / 'datalake-query'))
    from presto_query import load_env, start_connection, execute_query
    load_env(str(ROOT / '.env'))
    print("Conectando a datalake.despegar.com...")
    conn = start_connection(catalog='data', schema='analytics')
    out = {}

    def q(name, sql):
        print(f"  -> {name}...", end=' ', flush=True)
        cols, rows = execute_query(conn, sql.strip())
        print(f"OK ({len(rows)} filas)")
        return [list(r) for r in rows]

    try:
        out['ldp_daily'] = q('ldp_daily', Q_LDP_DAILY)
        out['ldp_country'] = q('ldp_country', Q_LDP_COUNTRY)
        out['ldp_totals'] = q('ldp_totals', Q_LDP_TOTALS)
        out['ldp_top'] = q('ldp_top', Q_LDP_TOP)
        out['ldp_mix'] = q('ldp_mix', Q_LDP_MIX)
        out['cf_daily'] = q('cf_daily', Q_CF_DAILY)
        out['pd_daily'] = q('pd_daily', Q_PD_DAILY)
        out['pkg_daily'] = q('pkg_daily', Q_PKG_DAILY)
        out['hdo_daily'] = q('hdo_daily', Q_HDO_DAILY)
        out['gv_daily'] = q('gv_daily', Q_GV_DAILY)
        out['gv_conv'] = q('gv_conv', q_gv_conv(date.today()))
        out['cq_a'] = q('cq_a', q_cq_a(date.today()))
        out['cl_a'] = q('cl_a', q_cl_a(date.today()))
        out['cl_b'] = q('cl_b', q_cl_b(date.today()))
        out['cl_c'] = q('cl_c', q_cl_c(date.today()))
        out['cl_d'] = q('cl_d', q_cl_d(date.today()))
        out['cq_b'] = q('cq_b', q_cq_b(date.today()))
        out['cq_p'] = q('cq_p', q_cq_p(date.today()))
        out['cq_c'] = q('cq_c', q_cq_c(date.today()))
        out['pz_a'] = q('pz_a', q_cq_a(date.today(), PZ_LAUNCH))
        out['pz_b'] = q('pz_b', q_cq_b(date.today(), PZ_LAUNCH, "('quotation-note-save','quotation-note-delete')"))
        out['pz_p'] = q('pz_p', q_cq_p(date.today(), PZ_LAUNCH))
        out['pz_c'] = q('pz_c', q_cq_c(date.today(), PZ_LAUNCH))
        out['pp_a'] = q('pp_a', q_pp_a(date.today()))
        out['pp_m'] = q('pp_m', q_pp_m(date.today()))
        out['pp_x'] = q('pp_x', q_pp_x(date.today()))
        out['pp_ctl'] = q('pp_ctl', q_pp_ctl(date.today()))
        out['pp_ag'] = q('pp_ag', q_pp_ag(date.today()))
        out['pp_agw'] = q('pp_agw', q_pp_agw(date.today()))
        for g, per in GV_CTR_PER.items():
            out['gv_ctr_' + g] = q('gv_ctr_' + g, q_gv_ctr(per))
        out['hdo_tot'] = q('hdo_tot', Q_HDO_TOT)
        out['hdo_part'] = q('hdo_part', Q_HDO_PART)
        return out, q   # q se reusa para las reservas de pago diferido
    except Exception:
        conn.close()
        raise


def build_ldp(cfg_old, r, today):
    dc = [[row[0], row[1]] + [num(x) for x in row[2:]] for row in r['ldp_daily']]   # [fecha, país, ref, non, link, sd, scope, nl, scope_nr]
    agg = {}
    for row in dc:
        a = agg.setdefault(row[0], [0] * 7)
        for i, x in enumerate(row[2:]):
            a[i] += x or 0
    daily = [[d] + v for d, v in sorted(agg.items())]
    cty = {row[0]: row for row in r['ldp_country']}
    tt = {row[0]: row for row in r['ldp_totals']}
    nr = tt.pop('ALL')
    countries = []
    for c in LDP_COUNTRIES:
        x, t = cty.get(c, [c, '', 0, 0, 0, 0, 0, 0]), tt.get(c, [c, 0, 0, 0])   # país prendido sin link nuevo todavía: fila en cero
        # [país, prendido, bookings link, GB link, agencias link, GB hoteles total, bookings hoteles total, canceladas link, repitieron]
        countries.append([c, LDP_LAUNCH[c], num(x[2]), num(x[3]), num(x[4]), num(t[1]), num(t[2]), num(x[5]), num(x[7])])
    A, T = cty['ALL'], cty['TOT']
    tot = {'nl': num(A[2]), 'gl': num(A[3]), 'ag': num(A[4]), 'gt': num(nr[1]), 'nt': num(nr[2]),
           'agt': num(nr[3]), 'nc': num(A[5]), 'gc': num(A[6]), 'rep': num(A[7]), 'hnc': num(T[5])}
    top = [[row[0], row[1], row[2], num(row[3]), num(row[4])] for row in r['ldp_top']]
    cfg = dict(cfg_old)
    cfg.pop('remote', None)   # ya no se usa
    mix = mix_blocks(r['ldp_mix'], today)
    cfg.update(kind='ldp', title=cfg_old.get('title', 'Link de pago en hoteles non ref'), asof=today.isoformat(),
               partial=(today + timedelta(days=1)).isoformat(), daily=daily, daily_c=dc, countries=countries, tot=tot, top=top, mix=mix, cf=build_cf(r['cf_daily'], today))
    return cfg


# ---- PDF de cotizaciones: uso del PDF + si las agencias cotizan más (bloques de 7 días alineados al lanzamiento) ----
CQ_LAUNCH = '2026-12-02'
PZ_LAUNCH = '2026-12-03'   # Personalización de cotizaciones (uso = notas guardadas o eliminadas)
CQ_PRE = 8   # bloques de 7 días previos
_CQ_CH = "('hoteldo-html-classic','hoteldo-html-gold','hoteldo-html-platinum','hoteldo-html-silver')"


def cq_window(today, L0=CQ_LAUNCH):
    L = date.fromisoformat(L0)
    return (L - timedelta(days=7 * CQ_PRE)).isoformat(), (today - timedelta(days=1)).isoformat()   # hasta ayer: hoy es parcial


def q_cq_a(today, L0=CQ_LAUNCH):
    f, t = cq_window(today, L0)
    return f"""
with q as (
  select upper(agency_code) ag, cast(created_at as date) d, products,
    case when products like '%HOTEL%' then 1 else 0 end h,
    case when products like '%FLIGHT%' then 1 else 0 end f,
    case when products is not null and products <> '' and cardinality(filter(split(products, ','), x -> x not in ('HOTEL','FLIGHT',''))) > 0 then 1 else 0 end o,
    case when products like '%HOTEL%' and products like '%FLIGHT%' then 1 else 0 end hf
  from raw.socrates_trip_quotations
  where cast(created_at as date) >= date '{f}' and cast(created_at as date) <= date '{t}' and channel_code in {_CQ_CH}),
fst as (
  select upper(agency_code) ag, min(cast(created_at as date)) primera
  from raw.socrates_trip_quotations
  where channel_code in {_CQ_CH} and cast(created_at as date) >= date '2025-01-01'
  group by 1)
select q.ag, cast(fst.primera as varchar) primera, cast(date_diff('day', date '{f}', q.d) / 7 as integer) blk,
  count(*) n, sum(h) h, sum(f) f, sum(o) o, sum(hf) hf
from q left join fst on fst.ag = q.ag
group by 1,2,3
"""


def q_cq_b(today, L0=CQ_LAUNCH, uso="('quotation-pdf')"):
    f, t = cq_window(today, L0)
    return f"""
with c as (
  select lower(trip_id) trip_id, upper(agency_code) ag, cast(created_at as date) d
  from raw.socrates_trip_quotations
  where cast(created_at as date) >= date '{L0}' and cast(created_at as date) <= date '{t}' and channel_code in {_CQ_CH}),
ev as (
  select regexp_extract(lower(u.url), 'quotations/(p[a-z][0-9a-f]{{40}})', 1) t, lower(u.fl) fl
  from sot.upa_reduction u
  where u.date >= '{L0}' and lower(u.ch) in {_CQ_CH} and lower(u.fl) in ('quotation-pdf','quotation-note-save','quotation-note-delete')),
et as (select t, count(case when fl in {uso} then 1 end) pdf, count(case when fl='quotation-note-save' then 1 end) nota from ev where t <> '' group by 1)
select cast(c.d as varchar) d, c.ag, count(*) n, count(case when coalesce(et.pdf,0)>0 then 1 end) n_pdf, sum(coalesce(et.pdf,0)) desc_pdf, count(case when coalesce(et.nota,0)>0 then 1 end) n_nota
from c left join et on et.t = c.trip_id
group by 1,2
"""


def q_cq_c(today, L0=CQ_LAUNCH):
    f, t = cq_window(today, L0)
    return f"""
select upper(q.agency_code) ag, max(upper(pp.country)) c
from raw.socrates_trip_quotations q left join lake.ch_bo_partner_partner pp on upper(pp.partner_code) = upper(q.agency_code)
where cast(q.created_at as date) >= date '{f}' and cast(q.created_at as date) <= date '{t}' and q.channel_code in {_CQ_CH}
group by 1
"""


def q_cq_p(today, L0=CQ_LAUNCH):
    f, t = cq_window(today, L0)
    return f"""
with q as (
  select cast(date_diff('day', date '{f}', cast(created_at as date)) / 7 as integer) blk, array_distinct(split(products, ',')) ps
  from raw.socrates_trip_quotations
  where cast(created_at as date) >= date '{f}' and cast(created_at as date) <= date '{t}' and channel_code in {_CQ_CH}
    and products is not null and products <> '')
select blk, p, count(*) n from q cross join unnest(ps) as t(p) where p <> '' group by 1,2
"""


def build_cq(cfg_old, r, today, L0=CQ_LAUNCH, p='cq', mode='pdf', title='PDF de cotizaciones'):
    f, t = cq_window(today, L0)
    f0, L = date.fromisoformat(f), date.fromisoformat(L0)
    last = date.fromisoformat(t)
    nb_all = (last - f0).days // 7 + 1
    blk = {b: dict(n=0, h=0, f=0, o=0, hf=0, ag=set()) for b in range(nb_all)}
    agpre, agblk, prim = {}, {}, {}
    for x in r[p + '_a']:
        ag, pr, b, n = x[0], x[1], int(x[2]), int(x[3])
        if b not in blk:
            continue
        z = blk[b]; z['n'] += n; z['h'] += int(x[4]); z['f'] += int(x[5]); z['o'] += int(x[6]); z['hf'] += int(x[7]); z['ag'].add(ag)
        prim[ag] = str(pr) if pr else ''
        agblk[(ag, b)] = n
        if b < CQ_PRE:
            agpre[ag] = agpre.get(ag, 0) + n
    done = [b for b in blk if f0 + timedelta(days=7 * (b + 1)) - timedelta(days=1) <= last]   # bloques completos
    uni = set(agpre)
    blocks = []
    for b in done:
        z = blk[b]
        act_u = len({a for a in z['ag'] if a in uni})
        nuevas = sum(1 for a, p in prim.items() if p and f0 <= date.fromisoformat(p) < f0 + timedelta(days=7 * (b + 1)) and f0 + timedelta(days=7 * b) <= date.fromisoformat(p)
                     and (a, b) in agblk)
        cot_u = sum(n for (aa, bb), n in agblk.items() if bb == b and aa in uni)   # cotizaciones de las agencias que ya cotizaban
        blocks.append([(f0 + timedelta(days=7 * b)).isoformat(), z['n'], len(z['ag']), z['h'], z['f'], z['o'], z['hf'], act_u, nuevas, cot_u])
    prods = {}   # cotizaciones que incluyen cada producto, por bloque completo (una cotización cuenta una vez por producto)
    for x in r[p + '_p']:
        if int(x[0]) in done:
            prods.setdefault(x[1], [0] * len(done))[done.index(int(x[0]))] = int(x[2])
    # segmentos del primer bloque posterior completo y de todos los posteriores juntos
    post = [b for b in done if b >= CQ_PRE]
    seg = {'ya': [0, 0], 'react': [0, 0], 'nueva': [0, 0]}   # [agencias, cotizaciones] (por bloque, sumadas)
    for b in post:
        for (a, bb), n in agblk.items():
            if bb != b:
                continue
            k = 'ya' if a in uni else ('nueva' if prim.get(a, '') >= L0 else 'react')
            seg[k][0] += 1; seg[k][1] += n
    # PDF desde el lanzamiento (hasta ayer)
    days, ags = {}, {}
    for x in r[p + '_b']:
        d, ag, n, npdf, dpdf, nn = str(x[0]), x[1], int(x[2]), int(x[3]), int(x[4] or 0), int(x[5])
        z = days.setdefault(d, [0, 0, 0, 0, 0, 0, set(), set()])
        z[0] += n; z[1] += npdf; z[2] += dpdf; z[3] += nn; z[6].add(ag)
        if npdf:
            z[7].add(ag)
        g = ags.setdefault(ag, [0, 0, 0, 0]); g[0] += n; g[1] += npdf; g[2] += dpdf; g[3] += nn
    daily = [[d, z[0], z[1], z[2], z[3], len(z[6]), len(z[7])] for d, z in sorted(days.items())]
    pu = [a for a, g in ags.items() if g[1] > 0]; npu = [a for a, g in ags.items() if g[1] == 0]
    pre_w = lambda L_: (sum(agpre.get(a, 0) for a in L_) / CQ_PRE / len(L_)) if L_ else 0
    pdf = dict(ag=len(ags), ag_pdf=len(pu), rep=sum(1 for a in pu if ags[a][1] >= 2), rep5=sum(1 for a in pu if ags[a][1] >= 5),
               n=sum(g[0] for g in ags.values()), n_pdf=sum(g[1] for g in ags.values()), desc=sum(g[2] for g in ags.values()), nota=sum(g[3] for g in ags.values()),
               cpa_si=(sum(ags[a][0] for a in pu) / len(pu)) if pu else 0, cpa_no=(sum(ags[a][0] for a in npu) / len(npu)) if npu else 0,
               pre_si=pre_w(pu), pre_no=pre_w(npu), nuevas=sum(1 for a in ags if prim.get(a, '') >= L0))
    # por país: [país, cot previo/sem, cot última sem, ag previo, ag última, nuevas previo, nuevas última, cot PDF post, cot post, ag PDF, ag post]
    ctry = {x[0]: (x[1] or 'N/D') for x in r[p + '_c']}
    lb = done[-1] if done and done[-1] >= CQ_PRE else None
    paises = []
    if lb is not None:
        cs = {}
        for (a, bb), n in agblk.items():
            z = cs.setdefault(ctry.get(a, 'N/D'), dict(cot=[0] * (lb + 1), ag=[0] * (lb + 1), nu=[0] * (lb + 1)))
            if bb <= lb:
                z['cot'][bb] += n; z['ag'][bb] += 1
                p_ = prim.get(a, '')
                if p_ and f0 + timedelta(days=7 * bb) <= date.fromisoformat(p_) < f0 + timedelta(days=7 * (bb + 1)):
                    z['nu'][bb] += 1
        pz = {}
        for a, g in ags.items():
            y = pz.setdefault(ctry.get(a, 'N/D'), [0, 0, 0, 0, 0]); y[0] += g[0]; y[1] += g[1]; y[2] += 1; y[3] += 1 if g[1] else 0; y[4] += 1 if prim.get(a, '') >= L0 else 0
        for c, z in cs.items():
            y = pz.get(c, [0, 0, 0, 0, 0])
            av = lambda v: sum(v[:CQ_PRE]) / CQ_PRE
            paises.append([c, av(z['cot']), z['cot'][lb], av(z['ag']), z['ag'][lb], av(z['nu']), z['nu'][lb], y[1], y[0], y[3], y[2], y[4]])
        paises.sort(key=lambda x: -x[1])
    paisw = {}   # cotizaciones por semana completa y país
    for (a_, bb), n in agblk.items():
        if bb in done:
            paisw.setdefault(ctry.get(a_, 'N/D'), [0] * len(done))[done.index(bb)] += n
    cfg = dict(cfg_old)
    cfg.update(kind='cq', paisw=paisw, paises=paises, lastb=(f0 + timedelta(days=7 * lb)).isoformat() if lb is not None else '', title=title, mode=mode, launch=L0, pre=CQ_PRE, from_=f, asof=today.isoformat(), last=t,
               blocks=blocks, prods=prods, uni=len(uni), seg=seg, daily=daily, pdf=pdf)
    return cfg


# ---- Cancel en Link de pago (prendida 2026-12-11): link = payment_methods LIKE '%REMOTE%'; 4 semanas previas (mismo día de la semana) vs días posteriores ----
CL_LAUNCH = '2026-12-11'


def cl_window(today):
    return (date.fromisoformat(CL_LAUNCH) - timedelta(days=28)).isoformat(), (today - timedelta(days=1)).isoformat()


def q_cl_a(today):
    f, t = cl_window(today)
    return f"""
WITH base AS (
  SELECT bi.creation_date dia, bi.transaction_code, bi.transaction_status st, bi.gb, upper(bi.agency_code) ag,
         CASE WHEN product.payment_methods LIKE '%REMOTE%' THEN 1 ELSE 0 END es_link
  FROM data.analytics.bi_sales_fact_sales_recognition bi
  LEFT JOIN data.lake.channels_bo_product product ON bi.origin_product_id = product.transaction_id
  WHERE bi.partition_period >= '2026-11' AND bi.creation_date >= DATE '{f}' AND bi.creation_date <= DATE '{t}'
    AND bi.channel IN ('hoteldo-html-classic','hoteldo-html-gold','hoteldo-html-platinum','hoteldo-html-silver'))
SELECT cast(dia as varchar) d,
 COUNT(DISTINCT CASE WHEN st='Confirmado' THEN transaction_code END) oc,
 round(SUM(CASE WHEN st='Confirmado' THEN gb END)) gc,
 COUNT(DISTINCT CASE WHEN es_link=1 AND st='Confirmado' THEN transaction_code END) lc,
 round(SUM(CASE WHEN es_link=1 AND st='Confirmado' THEN gb END)) lgc,
 COUNT(DISTINCT CASE WHEN es_link=1 AND st='Activo' THEN transaction_code END) la,
 COUNT(DISTINCT CASE WHEN es_link=1 AND st='Cancelado' THEN transaction_code END) lx,
 COUNT(DISTINCT CASE WHEN es_link=1 THEN transaction_code END) lg,
 COUNT(DISTINCT CASE WHEN es_link=1 AND st='Confirmado' THEN ag END) lag
FROM base GROUP BY 1 ORDER BY 1
"""


def q_cl_b(today):
    f, t = cl_window(today)
    return f"""
WITH lk AS (
  SELECT DISTINCT bi.transaction_code
  FROM data.analytics.bi_sales_fact_sales_recognition bi
  JOIN data.lake.channels_bo_product product ON bi.origin_product_id = product.transaction_id
  WHERE bi.partition_period >= '2026-10' AND bi.creation_date >= DATE '2026-10-01'
    AND bi.channel IN ('hoteldo-html-classic','hoteldo-html-gold','hoteldo-html-platinum','hoteldo-html-silver')
    AND product.payment_methods LIKE '%REMOTE%'),
can AS (
  SELECT transaction_code, MIN(creation_date) cd, MIN_BY(created_by, creation_datetime) cby
  FROM data.analytics.bi_requests_fact_cancellations
  WHERE creation_date >= DATE '{f}' AND creation_date <= DATE '{t}' AND state = 'Finalizado' GROUP BY 1)
SELECT cast(can.cd as varchar) d, COALESCE(trx.cancel_type,'SIN_MOTIVO') mot, can.cby, COUNT(DISTINCT trx.transaction_code) n
FROM analytics.bi_transactional_fact_transactions trx
JOIN lk ON cast(lk.transaction_code as varchar) = cast(trx.transaction_code as varchar)
JOIN can ON cast(can.transaction_code as varchar) = cast(trx.transaction_code as varchar)
WHERE trx.reservation_year_month >= DATE '2026-10-01' AND trx.channel LIKE '%hoteldo-html%'
GROUP BY 1,2,3 ORDER BY 1
"""


def q_cl_c(today):
    f, t = cl_window(today)
    # Caso = agencia + tipo de producto (buy_type_code) + día en que se generó y canceló una reserva con link.
    # "Volvió a reservar" = esa misma agencia generó otra reserva con link del mismo tipo de producto, el mismo día, DESPUÉS de la primera cancelación del caso
    # (así no cuenta los otros productos del mismo carrito). g: 1 = canceló la agencia, 2 = venció solo (timeout), 3 = otro motivo.
    return f"""
WITH canc AS (
  SELECT product_id, MIN(creation_date) cancel_date, MIN(creation_datetime) cts, MIN_BY(creation_reason, creation_datetime) cancel_reason
  FROM data.analytics.bi_requests_fact_cancellations
  WHERE creation_date >= DATE '{f}' AND creation_date <= DATE '{t}' AND state = 'Finalizado' GROUP BY 1),
link AS (
  SELECT bi.product_id, bi.transaction_code, UPPER(bi.agency_code) ag, bi.creation_date, bi.buy_type_code bt, r.date reserva_ts,
         BOOL_OR(bi.transaction_status = 'Confirmado') conf
  FROM data.analytics.bi_sales_fact_sales_recognition bi
  JOIN data.lake.channels_bo_product product ON bi.origin_product_id = product.transaction_id
  JOIN data.lake.chewie_reservation r ON bi.transaction_code = CAST(r.id AS BIGINT) AND r.last_version = TRUE
  WHERE bi.partition_period >= '2026-11' AND bi.creation_date >= DATE '{f}' AND bi.creation_date <= DATE '{t}'
    AND bi.channel IN ('hoteldo-html-classic','hoteldo-html-gold','hoteldo-html-platinum','hoteldo-html-silver')
    AND product.payment_methods LIKE '%REMOTE%'
  GROUP BY 1,2,3,4,5,6),
cases AS (
  SELECT c.ag, c.bt, c.creation_date dia, MIN(can.cts) cts,
         MIN(CASE can.cancel_reason WHEN 'AGENCY_CANCELED' THEN 1 WHEN 'TIMEOUT_CLIENT' THEN 2 WHEN 'TIMEOUT_MANAGER' THEN 2 ELSE 3 END) g
  FROM link c JOIN canc can ON can.product_id = c.product_id AND can.cancel_date = c.creation_date
  GROUP BY 1,2,3),
x AS (
  SELECT k.ag, k.bt, k.dia, k.g, COUNT(n.transaction_code) rb, COUNT(CASE WHEN n.conf THEN 1 END) rbc
  FROM cases k LEFT JOIN link n ON n.ag = k.ag AND n.bt = k.bt AND n.creation_date = k.dia AND to_unixtime(n.reserva_ts) > to_unixtime(k.cts)
  GROUP BY 1,2,3,4)
SELECT cast(dia as varchar) d, g, count(*) n, count(case when rb > 0 then 1 end) rb, count(case when rbc > 0 then 1 end) rbc
FROM x GROUP BY 1,2 ORDER BY 1
"""


def q_cl_d(today):
    f, t = cl_window(today)
    return f"""
WITH lk AS (
  SELECT DISTINCT bi.transaction_code
  FROM data.analytics.bi_sales_fact_sales_recognition bi
  JOIN data.lake.channels_bo_product product ON bi.origin_product_id = product.transaction_id
  WHERE bi.partition_period >= '2026-10' AND bi.creation_date >= DATE '2026-10-01'
    AND bi.channel IN ('hoteldo-html-classic','hoteldo-html-gold','hoteldo-html-platinum','hoteldo-html-silver')
    AND product.payment_methods LIKE '%REMOTE%'),
can AS (
  SELECT transaction_code, MIN(creation_date) cd, MIN(creation_datetime) cts
  FROM data.analytics.bi_requests_fact_cancellations
  WHERE creation_date >= DATE '{f}' AND creation_date <= DATE '{t}' AND state = 'Finalizado' GROUP BY 1)
SELECT CASE WHEN can.cd >= DATE '{CL_LAUNCH}' THEN 'post' ELSE 'pre' END per,
  CASE trx.cancel_type WHEN 'TIMEOUT_CLIENT' THEN 'Timeout cliente' WHEN 'AGENCY_CANCELED' THEN 'Agency canceled' ELSE 'Otros' END grp,
  count(*) n,
  round(approx_percentile((to_unixtime(can.cts) - to_unixtime(r.date))/3600.0, 0.5),2) h_med,
  count(case when (to_unixtime(can.cts) - to_unixtime(r.date))/3600.0 < 2 then 1 end) n2h
FROM analytics.bi_transactional_fact_transactions trx
JOIN lk ON cast(lk.transaction_code as varchar) = cast(trx.transaction_code as varchar)
JOIN can ON cast(can.transaction_code as varchar) = cast(trx.transaction_code as varchar)
JOIN data.lake.chewie_reservation r ON cast(r.id as varchar) = cast(trx.transaction_code as varchar) AND r.last_version = TRUE
WHERE trx.reservation_year_month >= DATE '2026-10-01' AND trx.channel LIKE '%hoteldo-html%'
GROUP BY 1,2
"""


def build_cl(cfg_old, r, today):
    f, t = cl_window(today)
    cfg = dict(cfg_old)
    cfg.update(kind='cl', title='Cancel en Link de pago', launch=CL_LAUNCH, from_=f, last=t, asof=today.isoformat(),
               days=[[str(x[0])] + [num(float(v)) if v is not None else 0 for v in x[1:]] for x in r['cl_a']],
               canc=[[str(x[0]), x[1], x[2], int(x[3])] for x in r['cl_b']],
               tiempo=[[x[0], x[1], int(x[2]), num(float(x[3])) if x[3] is not None else 0, int(x[4])] for x in r['cl_d']],
               rec=[[str(x[0]), int(x[1])] + [int(v) for v in x[2:]] for x in r['cl_c']])
    return cfg


def build_hdo(cfg_old, r, today):
    # daily: [fecha, país, reservas HDO pay, GB HDO pay, reservas HTML, GB HTML]
    daily = [[row[0], row[1]] + [num(float(x)) if x is not None else 0 for x in row[2:]] for row in r['hdo_daily']]   # algunos decimales llegan como texto
    ag = {row[0]: row for row in r['hdo_tot']}
    countries = []
    for c in HDO_LAUNCH:
        rows = [x for x in daily if x[1] == c and x[0] >= HDO_LAUNCH[c]]   # KPIs solo desde la prendida
        a = ag.get(c, [c, 0, 0])
        # [país, prendido, reservas HDO pay, GB HDO pay, reservas HTML, GB HTML, agencias HDO pay, agencias con venta]
        countries.append([c, HDO_LAUNCH[c], sum(x[2] for x in rows), sum(x[3] for x in rows),
                          sum(x[4] for x in rows), sum(x[5] for x in rows), num(a[1]), num(a[2])])
    A = ag.get('ALL', ['ALL', 0, 0])
    tot = {'nw': sum(x[2] for x in countries), 'gw': sum(x[3] for x in countries), 'nt': sum(x[4] for x in countries),
           'gt': sum(x[5] for x in countries), 'agw': num(A[1]), 'agt': num(A[2])}
    cfg = dict(cfg_old)
    cfg.update(kind='hdo', title=cfg_old.get('title', 'Combinaciones de MDP con HDO pay'), asof=today.isoformat(),
               daily=daily, countries=countries, tot=tot,
               partners=[[row[0], row[1], num(row[2]), num(float(row[3])) if row[3] is not None else 0] for row in r['hdo_part']])
    return cfg


def build_pd(cfg_old, r, q, today):
    cfg = dict(cfg_old)
    sql = cfg_old['query']
    bookings = [[str(x[0]), x[1], x[2], x[3], str(x[4]), num(x[5])] for x in q('pd_bookings', sql)]
    cfg.update(asof=today.isoformat(), partial=(today + timedelta(days=1)).isoformat(),
               daily=[[row[0], num(row[1]), num(row[2])] for row in r['pd_daily']], bookings=bookings,
               pkg=build_pkg(r['pkg_daily'], today))
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--no-push', action='store_true')
    ap.add_argument('--no-git', action='store_true')
    args = ap.parse_args()
    today = date.today()
    print(f"[{datetime.now():%Y-%m-%d %H:%M}] refresh iniciativas")

    if not args.no_git:
        try:
            git('checkout', '--', str(DATA))   # descarta restos de una corrida anterior fallida
        except RuntimeError:
            pass
        git('fetch', REMOTE, BRANCH)
        git('rebase', f'{REMOTE}/{BRANCH}')   # sin 'pull': evita 'Cannot rebase onto multiple branches'

    data = json.loads(DATA.read_text(encoding='utf-8'))
    cfgs = data['impact']['configs']
    r, q = fetch_all()
    cfgs['ldp'] = build_ldp(cfgs.get('ldp', {}), r, today)
    cfgs['hdo'] = build_hdo(cfgs.get('hdo', {}), r, today)
    data['impact']['map'].update({'Combinaciones de MDP con HDO pay|2026-10-26': 'hdo',
                                  'Combinaciones de MDP con HDO pay|2026-10-29': 'hdo'})
    cfgs['gv'] = build_gv(cfgs.get('gv', {}), r, today)
    cfgs['pp'] = build_pp(cfgs.get('pp', {}), r, today)
    cfgs['cq'] = build_cq(cfgs.get('cq', {}), r, today)
    data['impact']['map']['PDF de cotizaciones|2026-12-02'] = 'cq'
    cfgs['cl'] = build_cl(cfgs.get('cl', {}), r, today)
    data['impact']['map']['Cancel en Link de pago|2026-12-11'] = 'cl'
    cfgs['pz'] = build_cq(cfgs.get('pz', {}), r, today, PZ_LAUNCH, 'pz', 'pers', 'Personalización de cotizaciones')
    data['impact']['map']['Personalización de cotizaciones|2026-12-03'] = 'pz'
    data['impact']['map']['Promesa de pago en otros productos|2026-10-13'] = 'pp'
    data['impact']['map']['Grilla de tarifas y opciones rápidas en vuelos|2026-11-12'] = 'gv'
    cfgs['pd_ar'] = build_pd(cfgs['pd_ar'], r, q, today)
    data['updated'] = today.isoformat()
    DATA.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')

    subprocess.run([sys.executable, str(HERE / 'build_html.py'), str(DATA)], check=True)   # genera iniciativas_dashboard.html
    if args.no_git:
        print("OK — data.json y HTML locales actualizados (--no-git).")
        return

    git('add', str(DATA), str(HERE / 'iniciativas_dashboard.html'))
    if not git('diff', '--cached', '--name-only'):
        print("Sin cambios en los datos — nada para publicar.")
        return
    git('commit', '-m', f"Refresh Iniciativas {datetime.now():%Y-%m-%d %H:%M}")
    if args.no_push:
        print("Commit local hecho (--no-push).")
        return
    for intento in range(4):   # otras tareas (H2, bitácora) empujan a la misma rama: si rechaza, rebase y reintento
        try:
            git('push', REMOTE, BRANCH)
            break
        except RuntimeError:
            if intento == 3:
                raise
            git('fetch', REMOTE, BRANCH)
            git('rebase', f'{REMOTE}/{BRANCH}')
    print("OK — data.json y HTML publicados.")


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print(f"ERROR: {e}")
        sys.exit(1)
