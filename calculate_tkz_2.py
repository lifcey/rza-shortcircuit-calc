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
from collections import defaultdict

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
    return [(el_id, el.get("Name", el_id)) for el_id, el in elems.items() 
            if isinstance(el, dict) and el.get("Type") == "breaker"]

def find_sources(model):
    """Найти источники питания в модели"""
    elems = model.get("elements", {}) or {}
    sources = []
    for el_id, el in elems.items():
        if not isinstance(el, dict):
            continue
        el_type = el.get("Type", "").lower()
        el_name = el.get("Name", "").lower()
        if (el_type in ["system", "generator", "gen", "external", "network", "source", "transformer", "xfmr"] or 
            any(kw in el_name for kw in ["gen", "generator", "станция", "источник", "трансформатор", "transformer", "подстанция"])):
            sources.append(el_id)
    return list(set(sources))

def find_section_breakers(model):
    """Найти секционные/обходные выключатели"""
    elems = model.get("elements", {}) or {}
    section_breakers = []
    
    for el_id, el in elems.items():
        if not isinstance(el, dict) or el.get("Type") != "breaker":
            continue
            
        el_name = str(el.get("Name", "")).lower()
        
        # Ищем по названию
        section_keywords = ["секционный", "обходной", "секция", "перемычка", 
                           "section", "bypass", "coupling", "tie"]
        if any(kw in el_name for kw in section_keywords):
            section_breakers.append(el_id)
            continue
            
        # Дополнительная проверка: если выключатель подключен к двум шинам
        nodes = get_nodes_from_element(el)
        if len(nodes) == 2:
            # Проверяем, подключены ли оба узла к шинам
            bus_connections = 0
            for node_id in nodes:
                # Ищем элементы, подключенные к этому узлу
                for other_el_id, other_el in elems.items():
                    if other_el_id == el_id:
                        continue
                    other_nodes = get_nodes_from_element(other_el)
                    if node_id in other_nodes:
                        other_type = str(other_el.get("Type", "")).lower()
                        other_name = str(other_el.get("Name", "")).lower()
                        if (other_type in ["bus", "busbar", "bar", "node", "bussection"] or 
                            any(k in other_name for k in ['шина', 'bus', 'busbar', 'шины', 'bar'])):
                            bus_connections += 1
                            break
            
            if bus_connections >= 2:
                section_breakers.append(el_id)
    
    return list(set(section_breakers))

def get_breaker_state(model, breaker_id):
    """Получить текущее состояние выключателя"""
    el = model.get("elements", {}).get(breaker_id, {})
    if not isinstance(el, dict):
        return None
    
    # Проверяем разные форматы состояний
    if "states" in el and isinstance(el["states"], list) and len(el["states"]) > 0:
        state = el["states"][0]
        if all(state.get(f"{phase}isClosed", False) for phase in ["A", "B", "C"]):
            return "closed"
        elif not any(state.get(f"{phase}isClosed", False) for phase in ["A", "B", "C"]):
            return "open"
    
    # Альтернативные форматы
    if all(el.get(f"{phase}isClosed", False) for phase in ["A", "B", "C"]):
        return "closed"
    elif not any(el.get(f"{phase}isClosed", False) for phase in ["A", "B", "C"]):
        return "open"
    
    return "unknown"

# ----------------- ПАКЕТНАЯ ОБРАБОТКА -----------------

def create_batch_model(model, breaker_ids):
    """Создает модель с несколькими отключенными выключателями"""
    batch_model = deepcopy(model)
    
    for breaker_id in breaker_ids:
        el = batch_model.get("elements", {}).get(breaker_id)
        if el:
            try:
                if "states" in el and isinstance(el["states"], list) and len(el["states"])>0:
                    el["states"][0].update({"AisClosed":False,"BisClosed":False,"CisClosed":False})
                else:
                    el["states"]=[{"AisClosed":False,"BisClosed":False,"CisClosed":False}]
            except:
                el["AisClosed"]=el["BisClosed"]=el["CisClosed"]=False
    
    return batch_model

def analyze_batch_impact(batch_result, target_breaker_id, base_target_current, base_all_currents, threshold=0.05):
    """Анализирует влияние пакетного отключения"""
    target_current_after = batch_result.get(target_breaker_id, 0.0)
    
    # Влияние на целевой выключатель
    target_impact = 0.0
    if base_target_current > 1e-6:
        target_impact = abs(target_current_after - base_target_current) / base_target_current
    
    # Находим выключатели, на которые повлияло отключение пакета
    affected_breakers = set()
    for breaker_id, current_before in base_all_currents.items():
        current_after = batch_result.get(breaker_id, 0.0)
        if current_before > 1e-6 and current_after < current_before * 0.5:  # Упал более чем на 50%
            affected_breakers.add(breaker_id)
    
    return target_impact, affected_breakers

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
        return out.get("elements", out)
    return {}

def extract_currents(resp_map):
    res = {}
    for eid, dat in (resp_map.items() if isinstance(resp_map, dict) else []):
        best_mag = 0.0
        if isinstance(dat, dict):
            if "I" in dat:
                I = dat["I"]
                if isinstance(I, list) and len(I) > 0:
                    if isinstance(I[0], (list, tuple)):
                        for pair in I:
                            try:
                                re, im = float(pair[0]), float(pair[1])
                                mag, _ = to_polar(re, im)
                                if mag > best_mag:
                                    best_mag = mag
                            except:
                                continue
                    elif len(I) == 2:
                        try:
                            best_mag, _ = to_polar(float(I[0]), float(I[1]))
                        except:
                            pass
            elif "re" in dat and "im" in dat:
                try:
                    best_mag, _ = to_polar(float(dat.get("re",0)), float(dat.get("im",0)))
                except:
                    pass
        res[eid] = best_mag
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
                print(f" ⚠️ Ошибка расчета (попытка {attempt + 1}/{max_retries}): {e}")
                time.sleep(retry_delay)
            else:
                print(f"❌ Ошибка расчета после {max_retries} попыток: {e}")
                return None

# ----------------- ПОИСК ВЫКЛЮЧАТЕЛЕЙ ШИН И ГЕНЕРАЦИИ -----------------

def find_bus_and_generation_breakers(model):
    """Найти выключатели, подключенные к шинам и генерации"""
    elems = model.get("elements", {}) or {}
    
    # Находим шины
    bus_nodes = set()
    for el_id, el in elems.items():
        if not isinstance(el, dict):
            continue
        el_type = str(el.get('Type', '')).lower()
        el_name = str(el.get('Name', '')).lower()
        if (el_type in ["bus", "busbar", "bar", "node", "bussection"] or 
            any(k in el_name for k in ['шина', 'bus', 'busbar', 'шины', 'bar'])):
            nodes = get_nodes_from_element(el)
            bus_nodes.update(nodes)
    
    # Находим источники (генерация)
    sources = find_sources(model)
    source_nodes = set()
    for source_id in sources:
        nodes = get_nodes_from_element(elems.get(source_id, {}))
        source_nodes.update(nodes)
    
    # Находим выключатели, подключенные к шинам или генерации
    relevant_breakers = []
    for el_id, el in elems.items():
        if not isinstance(el, dict) or el.get('Type') != 'breaker':
            continue
        nodes = set(get_nodes_from_element(el))
        if nodes & bus_nodes or nodes & source_nodes:
            relevant_breakers.append(el_id)
    
    return relevant_breakers

# ----------------- ОСНОВНАЯ ФУНКЦИЯ -----------------

def calculate_tkz(target_breaker=None, model_path="model4.json"):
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
        return
    
    target_breaker_id = name2id[target_breaker]
    print(f"🎯 Анализ выключателя: {target_breaker} (id={target_breaker_id})")
    
    # Проверяем состояние секционных выключателей
    print("\n🔍 Проверка секционных/обходных выключателей...")
    section_breakers = find_section_breakers(model)
    
    open_section_breakers = []
    for breaker_id in section_breakers:
        state = get_breaker_state(model, breaker_id)
        breaker_name = id2name.get(breaker_id, breaker_id)
        if state == "open":
            print(f" ℹ️ Секционный выключатель {breaker_name} отключен - пропускаем")
            open_section_breakers.append(breaker_id)
        elif state == "closed":
            print(f" ⚡ Секционный выключатель {breaker_name} включен - будет учтен в анализе")
        else:
            print(f" ❓ Секционный выключатель {breaker_name} - состояние неизвестно")
    
    # 1. Базовый расчёт
    print("\n🔍 Базовый расчет...")
    base_result = do_tkzf_fast(session, model, max_retries=3, retry_delay=5)
    if not base_result:
        print("❌ Базовый расчёт не удался")
        return
    
    base_currents = extract_currents(base_result)
    base_target_current = base_currents.get(target_breaker_id, 0.0)
    print(f"📊 Базовый ток через {target_breaker}: {base_target_current:.6f} kA")
    
    # Сохраняем базовые токи всех выключателей
    base_all_currents = {bid: base_currents.get(bid, 0.0) for bid, _ in all_breakers}
    
    # 2. Находим выключатели для анализа
    print("\n🔍 Поиск выключателей шин и генерации...")
    all_candidates = find_bus_and_generation_breakers(model)
    
    # Убираем целевой выключатель и отключенные секционные
    all_candidates = [b for b in all_candidates 
                     if b != target_breaker_id and b not in open_section_breakers]
    
    if not all_candidates:
        print("❌ Не найдено выключателей для анализа")
        return
    
    print(f" 📊 Найдено кандидатов: {len(all_candidates)}")
    
    # 3. ПАКЕТНЫЙ АНАЛИЗ
    impact_results = []
    excluded_breakers = set()
    detailed_analysis_candidates = set()  # Кандидаты для детального анализа
    remaining_candidates = all_candidates.copy()
    api_calls = 1
    
    print(f"\n🔍 Начинаем пакетный анализ...")
    batch_size = 5
    batch_number = 0
    
    while remaining_candidates:
        batch_number += 1
        # Берем следующую группу из 5 выключателей
        current_batch = remaining_candidates[:batch_size]
        batch_names = [id2name.get(bid, bid) for bid in current_batch]
        
        print(f"\n📦 ПАКЕТ {batch_number}: {', '.join(batch_names)}")
        print(f" 📊 Осталось кандидатов: {len(remaining_candidates)}")
        print(f" 🔌 Исключено выключателей: {len(excluded_breakers)}")
        print(f" 🔍 Кандидатов для детального анализа: {len(detailed_analysis_candidates)}")
        
        # Создаем модель с отключенной группой выключателей
        batch_model = create_batch_model(model, current_batch)
        
        # Запускаем расчет для пакета
        res_raw = do_tkzf_fast(session, batch_model, max_retries=2, retry_delay=3)
        api_calls += 1
        
        if not res_raw:
            print(f" ⚠️ Ошибка расчета пакета, пропускаем")
            # Удаляем текущий пакет из оставшихся кандидатов
            remaining_candidates = remaining_candidates[batch_size:]
            continue
        
        curr = extract_currents(res_raw)
        
        # Анализируем влияние пакета на целевой выключатель
        target_impact, affected_breakers = analyze_batch_impact(
            curr, target_breaker_id, base_target_current, base_all_currents
        )
        
        print(f" ⚡ Влияние пакета на целевой: {target_impact:.3%}")
        print(f" 🔌 Затронуто выключателей: {len(affected_breakers)}")
        
        # РЕШЕНИЕ: что делать с этим пакетом?
        if target_impact >= 0.05:  # Влияние ≥5%
            print(f" ✅ Пакет ВАЖЕН - добавляем для детального анализа")
            # Добавляем все выключатели пакета в детальный анализ
            detailed_analysis_candidates.update(current_batch)
        else:  # Влияние <5%
            print(f" ❌ Пакет НЕВАЖЕН - исключаем")
            # Исключаем весь пакет
            excluded_breakers.update(current_batch)
            # Исключаем все затронутые выключатели (ток упал >50%)
            excluded_breakers.update(affected_breakers)
            print(f" 🔌 Исключено выключателей пакета: {len(current_batch)}")
            print(f" 🔌 Исключено затронутых выключателей: {len(affected_breakers)}")
        
        # Удаляем обработанный пакет из оставшихся кандидатов
        remaining_candidates = remaining_candidates[batch_size:]
    
    # 4. ДЕТАЛЬНЫЙ АНАЛИЗ важных кандидатов
    print(f"\n🔍 Детальный анализ важных кандидатов...")
    detailed_results = []
    remaining_detailed = list(detailed_analysis_candidates)
    
    for i, candidate_id in enumerate(remaining_detailed, 1):
        candidate_name = id2name.get(candidate_id, candidate_id)
        
        print(f"\n {i}. Детальный анализ {candidate_name}")
        print(f" 📊 Осталось для детального анализа: {len(remaining_detailed) - i}")
        
        # Создаем модель с одним отключенным выключателем
        m2 = create_batch_model(model, [candidate_id])
        
        # Запускаем расчет
        res_raw = do_tkzf_fast(session, m2, max_retries=2, retry_delay=3)
        api_calls += 1
        
        if not res_raw:
            print(f" ⚠️ Ошибка, пропускаем")
            continue
        
        curr = extract_currents(res_raw)
        target_curr = curr.get(target_breaker_id, 0.0)
        
        # Проверяем влияние на целевой выключатель
        target_impact = 0.0
        if base_target_current > 1e-6:
            target_impact = abs(target_curr - base_target_current) / base_target_current
        
        detailed_results.append({
            'breaker_id': candidate_id,
            'breaker_name': candidate_name,
            'target_current': target_curr,
            'target_impact': target_impact
        })
        
        print(f" ⚡ Ток через целевой: {target_curr:.6f} kA")
        print(f" 📈 Влияние: {target_impact:+.3%}")
    
    # 5. Анализ результатов
    valid_results = [r for r in detailed_results if r['target_current'] > 1e-6]
    
    if not valid_results:
        print("❌ Нет корректных результатов")
        return
    
    # Сортируем по току
    sorted_by_current = sorted(valid_results, key=lambda x: x['target_current'], reverse=True)
    max_current_result = sorted_by_current[0] if sorted_by_current else None
    min_current_result = sorted_by_current[-1] if sorted_by_current else None
    
    t_exec = time.time() - start_time
    
    print(f"\n🎯 РЕЗУЛЬТАТЫ ДЛЯ {target_breaker}:")
    print("=" * 60)
    print(f"📊 БАЗОВЫЙ ток: {base_target_current:.6f} kA")
    print(f"📊 Исходных кандидатов: {len(all_candidates)}")
    print(f"📦 Обработано пакетов: {batch_number}")
    print(f"🔍 Кандидатов для детального анализа: {len(detailed_analysis_candidates)}")
    print(f"🔌 Исключено выключателей: {len(excluded_breakers)}")
    print(f"📊 Детально проанализировано: {len(detailed_results)}")
    print(f"📊 Действительных результатов: {len(valid_results)}")
    print(f"📈 Эффективность: {len(detailed_results)}/{len(all_candidates)} выключателей")
    print()
    
    if max_current_result:
        print(f"⚡ МАКСИМАЛЬНЫЙ ток: {max_current_result['target_current']:.6f} kA")
        print(f" Отключение: {max_current_result['breaker_name']}")
        print(f" Влияние: {max_current_result['target_impact']:+.3%}")
    
    if min_current_result:
        print(f"\n⚡ МИНИМАЛЬНЫЙ ток: {min_current_result['target_current']:.6f} kA")
        print(f" Отключение: {min_current_result['breaker_name']}")
        print(f" Влияние: {min_current_result['target_impact']:+.3%}")
    
    # Топ-5 результатов
    print(f"\n🏆 ТОП-5 результатов по току:")
    for i, result in enumerate(sorted_by_current[:5]):
        print(f" {i+1}. {result['breaker_name']}: {result['target_current']:.6f} kA ({result['target_impact']:+.3%})")
    
    print(f"\n⏱ Время расчета: {t_exec:.1f} сек")
    print(f"📞 API вызовов: {api_calls}")

# ----------------- CLI -----------------

def main():
    parser = argparse.ArgumentParser(description="Анализ влияния отключения выключателей на целевой выключатель")
    parser.add_argument("--breaker", required=True, help="Целевой выключатель (Name)")
    parser.add_argument("--model", default="model4.json", help="JSON модели")
    args = parser.parse_args()
    
    calculate_tkz(
        target_breaker=args.breaker,
        model_path=args.model
    )

if __name__ == "__main__":
    main()