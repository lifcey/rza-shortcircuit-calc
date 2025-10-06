#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import json
import math
import time
import requests
from copy import deepcopy
from dotenv import load_dotenv
import argparse

# ----------------- УТИЛИТЫ -----------------

def to_polar(re: float, im: float):
    """Комплекс -> (модуль, угол в градусах)."""
    return math.hypot(re, im), math.degrees(math.atan2(im, re))

def load_model(path="model4.json"):
    with open(path, encoding="utf-8") as f:
        return json.load(f)

def get_nodes_from_element(el):
    if not isinstance(el, dict):
        return []
    if "Nodes" in el:
        nodes = el["Nodes"]
    elif "Node" in el:
        nodes = el["Node"]
    else:
        nodes = []
    if isinstance(nodes, list):
        return nodes
    if nodes is None:
        return []
    return [nodes]

def find_breakers(model):
    elems = model.get("elements", {}) or {}
    return [(el_id, el.get("Name", el_id)) for el_id, el in elems.items() if isinstance(el, dict) and el.get("Type") == "breaker"]

# ----------------- НОРМАЛИЗАЦИЯ -----------------

def normalize_calc_output(out):
    if out is None:
        return {}
    if isinstance(out, str):
        try:
            out = json.loads(out)
        except:
            return {}
    if isinstance(out, dict):
        if "elements" in out:
            el = out["elements"]
        elif "Elements" in out:
            el = out["Elements"]
        else:
            el = out
    else:
        el = out
    if isinstance(el, list):
        mapping = {}
        for item in el:
            if isinstance(item, dict):
                key = item.get("Id") or item.get("id") or item.get("ElementId") or item.get("Name")
                if key is None:
                    key = str(len(mapping))
                mapping[key] = item
        return mapping
    if isinstance(el, dict):
        return el
    return {}

def extract_currents(resp_map):
    res = {}
    for eid, dat in (resp_map.items() if isinstance(resp_map, dict) else []):
        best_mag = 0.0
        best_ang = 0.0
        if isinstance(dat, dict) and "I" in dat:
            I = dat["I"]
            if isinstance(I, list) and len(I) > 0 and isinstance(I[0], (list, tuple)):
                for pair in I:
                    try:
                        re, im = float(pair[0]), float(pair[1])
                        mag, ang = to_polar(re, im)
                        if mag > best_mag:
                            best_mag, best_ang = mag, ang
                    except:
                        continue
            elif isinstance(I, list) and len(I) == 2:
                try:
                    best_mag, best_ang = to_polar(float(I[0]), float(I[1]))
                except:
                    pass
            elif isinstance(I, dict):
                try:
                    best_mag, best_ang = to_polar(float(I.get("re",0)), float(I.get("im",0)))
                except:
                    pass
        if best_mag == 0.0:
            re, im = dat.get("re",0.0), dat.get("im",0.0)
            try:
                best_mag, best_ang = to_polar(float(re), float(im))
            except:
                pass
        res[eid] = (best_mag, best_ang)
    return res

# ----------------- ВЫЗОВ API -----------------

def do_tkzf_fast(session, mdl, max_retries=3, retry_delay=5):
    """Запуск расчета с повторными попытками"""
    tkz_url = "https://labrza.ru/api/v1/general/tkzf/calc"
    
    for attempt in range(max_retries):
        try:
            files = {"upload_file": ("model.json", json.dumps(mdl), "application/json")}
            params = {"precision": "low", "tolerance": 1e-4}
            resp = session.post(tkz_url, files=files, params=params, timeout=30)
            resp.raise_for_status()
            return normalize_calc_output(resp.json())
        except Exception as e:
            if attempt < max_retries - 1:
                print(f"   ⚠️ Ошибка расчета (попытка {attempt + 1}/{max_retries}): {e}")
                print(f"   Повтор через {retry_delay} сек...")
                time.sleep(retry_delay)
            else:
                print(f"❌ Ошибка расчета после {max_retries} попыток: {e}")
                return None

# ----------------- ТОПОАНАЛИЗ -----------------

def analyze_network_topology(model, all_breakers, target_breaker_id, id2name, radius=2, threshold=5):
    elems = model.get("elements", {}) or {}
    target_el = elems.get(target_breaker_id, {})
    target_nodes = get_nodes_from_element(target_el)
    if not target_nodes:
        print("❌ Не удалось определить узлы целевого выключателя.")
        return []
    print(f"   📍 Узлы целевого выключателя: {target_nodes}")

    node_to_breakers = {}
    for bid, _name in all_breakers:
        el = elems.get(bid, {})
        nodes = get_nodes_from_element(el)
        for n in nodes:
            node_to_breakers.setdefault(n, set()).add(bid)

    adjacency = {}
    for el_id, el in elems.items():
        nodes = get_nodes_from_element(el)
        if len(nodes) >= 2:
            for i in range(len(nodes)):
                for j in range(i + 1, len(nodes)):
                    adjacency.setdefault(nodes[i], set()).add(nodes[j])
                    adjacency.setdefault(nodes[j], set()).add(nodes[i])

    visited = set(target_nodes)
    queue = [(n, 0) for n in target_nodes]
    reachable = set(target_nodes)
    while queue:
        node, depth = queue.pop(0)
        if depth >= radius:
            continue
        for nb in adjacency.get(node, []):
            if nb not in visited:
                visited.add(nb)
                reachable.add(nb)
                queue.append((nb, depth + 1))

    candidate_breakers = []
    for bid, name in all_breakers:
        if bid == target_breaker_id:
            continue
        nodes = get_nodes_from_element(elems.get(bid, {}))
        if any(n in reachable for n in nodes):
            candidate_breakers.append(bid)

    if len(candidate_breakers) < threshold:
        extras = [bid for bid, _ in all_breakers if bid not in candidate_breakers and bid != target_breaker_id]
        need = max(0, threshold - len(candidate_breakers))
        candidate_breakers.extend(extras[:need])

    print("   🏆 Кандидаты для анализа:")
    for i, bid in enumerate(candidate_breakers, 1):
        print(f"      {i}. {id2name.get(bid, bid)}")
    return candidate_breakers

# ----------------- ОСНОВНАЯ ФУНКЦИЯ -----------------

def calculate_tkz(target_breaker=None, model_path="model4.json", radius=2, threshold=5):
    start_time = time.time()
    load_dotenv()

    USER = os.getenv("LABRZA_USER")
    PASS = os.getenv("LABRZA_PASS")
    if not USER or not PASS:
        print("❌ Укажите LABRZA_USER и LABRZA_PASS в .env")
        return

    session = requests.Session()
    auth_url = "https://labrza.ru/api/v1/auth/login"
    try:
        r = session.post(auth_url, data={"grant_type":"password","username":USER,"password":PASS},
                         headers={"Content-Type":"application/x-www-form-urlencoded"}, timeout=10)
        r.raise_for_status()
        token = r.json().get("access_token")
        if not token:
            print("❌ В ответе нет access_token")
            return
        session.headers.update({"Authorization": f'Bearer {token}'})
        print("✅ Авторизация успешна")
    except Exception as e:
        print(f"❌ Ошибка авторизации: {e}")
        return

    model = load_model(model_path)
    all_breakers = find_breakers(model)
    id2name = {bid:name for bid,name in all_breakers}
    name2id = {name:bid for bid,name in all_breakers}

    if not target_breaker or target_breaker not in name2id:
        print("❌ Укажите корректный целевой выключатель")
        print("   Доступные выключатели:", [name for name in name2id.keys()])
        return
    
    target_breaker_id = name2id[target_breaker]
    print(f"🎯 Анализ выключателя: {target_breaker} (id={target_breaker_id})")

    # 1. Топология
    candidate_breakers = analyze_network_topology(model, all_breakers, target_breaker_id, id2name, radius, threshold)
    if not candidate_breakers:
        print("❌ Нет кандидатов")
        return

    # 2. Базовый расчёт
    print("🔍 Базовый расчет...")
    base_result = do_tkzf_fast(session, model, max_retries=3, retry_delay=5)
    if not base_result:
        print("❌ Базовый расчёт не удался после 3 попыток")
        print("   Возможные причины:")
        print("   - Нет доступа к расчету TKZF")
        print("   - Сервер перегружен")
        print("   - Проверьте правильность модели")
        return
    
    base_current = extract_currents(base_result).get(target_breaker_id, (0.0,0.0))[0]
    print(f"📊 Базовый ток: {base_current:.6f} kA")

    # 3. Точный пересчёт
    impact_results = {}
    api_calls = 1
    
    for i, bid in enumerate(candidate_breakers, 1):
        print(f"   {i}/{len(candidate_breakers)}: Анализ {id2name.get(bid,bid)}")
        m2 = deepcopy(model)
        el = m2.get("elements", {}).get(bid)
        
        if el:
            try:
                if "states" in el and isinstance(el["states"], list) and len(el["states"])>0:
                    el["states"][0].update({"AisClosed":False,"BisClosed":False,"CisClosed":False})
                else:
                    el["states"]=[{"AisClosed":False,"BisClosed":False,"CisClosed":False}]
            except:
                el["AisClosed"]=el["BisClosed"]=el["CisClosed"]=False

        res_raw = do_tkzf_fast(session, m2, max_retries=2, retry_delay=3)
        api_calls += 1
        
        if not res_raw:
            print(f"      ⚠️ Ошибка для {bid}, пропускаем")
            continue
            
        curr = extract_currents(res_raw)
        target_curr = curr.get(target_breaker_id, (0.0,0.0))[0]
        
        # Фильтрация нулевых токов
        if target_curr < 1e-6:
            print(f"      ⚠️ Нулевой ток ({target_curr:.6f} kA) для {bid}, пропускаем")
            continue
            
        # Расчет влияния
        if abs(base_current) > 1e-6:
            impact = abs(target_curr - base_current) / base_current
        else:
            impact = 0.0
            
        impact_results[bid] = {
            "current": target_curr,
            "impact": impact,
            "name": id2name.get(bid, bid)
        }

    if not impact_results:
        print("❌ Нет корректных результатов (все токи нулевые или ошибки)")
        return

    # Сортировки
    sorted_by_impact = sorted(impact_results.items(), key=lambda x: x[1]['impact'], reverse=True)
    sorted_by_current = sorted(impact_results.items(), key=lambda x: x[1]['current'], reverse=True)
    
    max_by_impact = sorted_by_impact[0][1] if sorted_by_impact else None
    min_by_impact = sorted_by_impact[-1][1] if sorted_by_impact else None
    max_by_current = sorted_by_current[0][1] if sorted_by_current else None
    min_by_current = sorted_by_current[-1][1] if sorted_by_current else None

    t_exec = time.time() - start_time

    print(f"\n🎯 РЕЗУЛЬТАТЫ ДЛЯ {target_breaker}:")
    
    if max_by_current:
        print(f"⚡ МАКС ток: {max_by_current['current']:.6f} kA ({max_by_current['name']})")
    if min_by_current:
        print(f"⚡ МИН ток: {min_by_current['current']:.6f} kA ({min_by_current['name']})")
    
    if max_by_impact:
        change_sign = "+" if max_by_impact['current'] > base_current else "-"
        print(f"📈 МАКС влияние: {max_by_impact['current']:.6f} kA ({max_by_impact['name']}, {change_sign}{abs(max_by_impact['impact']*100):.2f}%)")
    
    if min_by_impact:
        change_sign = "+" if min_by_impact['current'] > base_current else "-"
        print(f"📉 МИН влияние: {min_by_impact['current']:.6f} kA ({min_by_impact['name']}, {change_sign}{abs(min_by_impact['impact']*100):.2f}%)")
    
    print(f"📊 БАЗОВЫЙ ток: {base_current:.6f} kA")
    print(f"⏱ Время расчета: {t_exec:.1f} сек, API вызовов: {api_calls}")

    if sorted_by_impact:
        print("\n🏆 ТОП РЕЗУЛЬТАТОВ (по влиянию):")
        for i, (bid, res) in enumerate(sorted_by_impact[:10], 1):
            change_sign = "+" if res['current'] > base_current else "-"
            print(f"   {i}. {res['name']}: {res['current']:.6f} kA ({change_sign}{abs(res['impact']*100):.2f}%)")
    else:
        print("\n⚠️ Нет результатов для отображения")

# ----------------- CLI -----------------

def main():
    parser = argparse.ArgumentParser(description="Анализ токов КЗ через выключатель")
    parser.add_argument("--breaker", required=True, help="Целевой выключатель (Name)")
    parser.add_argument("--model", default="model4.json", help="JSON модели")
    parser.add_argument("--radius", type=int, default=2, help="Радиус BFS")
    parser.add_argument("--threshold", type=int, default=5, help="Минимальное число кандидатов")
    args = parser.parse_args()
    
    calculate_tkz(
        target_breaker=args.breaker,
        model_path=args.model,
        radius=args.radius,
        threshold=args.threshold
    )

if __name__ == "__main__":
    main()