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
from collections import defaultdict, deque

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

# ----------------- НОРМАЛИЗАЦИЯ И ИЗВЛЕЧЕНИЕ ТОКОВ -----------------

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
    """Извлечение токов из результатов расчета"""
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
                time.sleep(retry_delay)
            else:
                print(f"❌ Ошибка расчета после {max_retries} попыток: {e}")
                return None

# ----------------- ГАРАНТИРОВАННЫЙ АНАЛИЗ -----------------

def find_all_potential_breakers(model, target_breaker_id, base_currents):
    """Найти ВСЕ потенциально важные выключатели"""
    print("🎯 ПОИСК ВСЕХ ПОТЕНЦИАЛЬНЫХ ВЫКЛЮЧАТЕЛЕЙ")
    
    elems = model.get("elements", {})
    all_breakers = find_breakers(model)
    
    candidates = set()
    
    # 1. Все выключатели с током > 0.1 кА
    for breaker_id, breaker_name in all_breakers:
        if breaker_id in base_currents:
            current = base_currents[breaker_id][0]
            if current > 0.1:
                candidates.add(breaker_id)
                print(f"   🔥 {breaker_name}: {current:.6f} kA")
    
    # 2. Все выключатели на тех же узлах
    target_nodes = set(get_nodes_from_element(elems.get(target_breaker_id, {})))
    for breaker_id, breaker_name in all_breakers:
        breaker_nodes = set(get_nodes_from_element(elems.get(breaker_id, {})))
        if target_nodes & breaker_nodes:
            candidates.add(breaker_id)
            current = base_currents.get(breaker_id, (0.0, 0.0))[0]
            if breaker_id not in base_currents or base_currents[breaker_id][0] <= 0.1:
                print(f"   🔗 {breaker_name}: на одном узле")
    
    # 3. Добавляем целевой выключатель
    candidates.add(target_breaker_id)
    
    result = list(candidates)
    print(f"✅ Найдено потенциальных выключателей: {len(result)}")
    return result

def comprehensive_single_analysis(session, model, target_breaker_id, candidate_breakers):
    """Всесторонний анализ одиночных отключений"""
    print("\n🔍 ВСЕСТОРОННИЙ АНАЛИЗ ОДИНОЧНЫХ ОТКЛЮЧЕНИЙ")
    
    sc_results = {}
    all_breakers = find_breakers(model)
    base_result = do_tkzf_fast(session, model, max_retries=2, retry_delay=3)
    base_currents = extract_currents(base_result) if base_result else {}
    target_base_current = base_currents.get(target_breaker_id, (0.0, 0.0))[0]
    
    for i, breaker_id in enumerate(candidate_breakers, 1):
        if breaker_id == target_breaker_id:
            continue
            
        breaker_name = next((name for bid, name in all_breakers if bid == breaker_id), breaker_id)
        print(f"   {i}/{len(candidate_breakers)}: Анализ {breaker_name}")
        
        # Отключаем выключатель
        test_model = deepcopy(model)
        el = test_model.get("elements", {}).get(breaker_id)
        
        if el:
            try:
                if "states" in el and isinstance(el["states"], list) and len(el["states"]) > 0:
                    el["states"][0].update({"AisClosed": False, "BisClosed": False, "CisClosed": False})
                else:
                    el["states"] = [{"AisClosed": False, "BisClosed": False, "CisClosed": False}]
            except:
                el["AisClosed"] = el["BisClosed"] = el["CisClosed"] = False

        # Расчет
        sc_result = do_tkzf_fast(session, test_model, max_retries=2, retry_delay=3)
        
        if sc_result:
            sc_currents = extract_currents(sc_result)
            target_sc_current = sc_currents.get(target_breaker_id, (0.0, 0.0))[0]
            change = target_sc_current - target_base_current
            
            sc_results[breaker_id] = {
                "name": breaker_name,
                "short_circuit_current": target_sc_current,
                "improvement": change,
                "model": test_model,
                "disabled_breakers": [breaker_name]  # Для одиночных отключений
            }
            
            if abs(change) > 1e-6:
                trend = "📈" if change > 0 else "📉"
                print(f"      {trend} Ток: {target_sc_current:.6f} kA (изменение: {change:+.6f} kA)")
            else:
                print(f"      ➡️ Ток: {target_sc_current:.6f} kA (без изменений)")
        else:
            print(f"      ❌ Ошибка расчета")
    
    return sc_results, target_base_current

def force_combination_testing(session, model, target_breaker_id, sc_results, base_current):
    """Принудительное тестирование комбинаций"""
    print("\n💥 ПРИНУДИТЕЛЬНОЕ ТЕСТИРОВАНИЕ КОМБИНАЦИЙ")
    
    # Находим ВСЕ выключатели, которые хоть как-то влияют на ток
    all_breakers = list(sc_results.keys())
    
    if len(all_breakers) < 2:
        print("   ❌ Недостаточно выключателей для комбинаций")
        return None, base_current, [], []
    
    # Сортируем по улучшению
    sorted_breakers = sorted(all_breakers, 
                           key=lambda bid: sc_results[bid]["improvement"], 
                           reverse=True)
    
    # Берем топ-3 для комбинаций
    top_breakers = sorted_breakers[:3]
    top_names = [sc_results[bid]["name"] for bid in top_breakers]
    
    print(f"   🔬 Тестируем комбинацию: {', '.join(top_names)}")
    
    # Создаем модель с комбинацией отключений
    test_model = deepcopy(model)
    for breaker_id in top_breakers:
        el = test_model.get("elements", {}).get(breaker_id)
        if el:
            try:
                if "states" in el and isinstance(el["states"], list) and len(el["states"]) > 0:
                    el["states"][0].update({"AisClosed": False, "BisClosed": False, "CisClosed": False})
                else:
                    el["AisClosed"] = el["BisClosed"] = el["CisClosed"] = False
            except:
                pass
    
    # Расчет комбинации
    combo_result = do_tkzf_fast(session, test_model, max_retries=2, retry_delay=3)
    
    combo_data = {
        "model": test_model,
        "disabled_breakers": top_names,
        "short_circuit_current": base_current
    }
    
    if combo_result:
        combo_currents = extract_currents(combo_result)
        combo_current = combo_currents.get(target_breaker_id, (0.0, 0.0))[0]
        improvement = combo_current - base_current
        
        combo_data["short_circuit_current"] = combo_current
        
        print(f"   📊 Результат: {combo_current:.6f} kA (изменение: {improvement:+.6f} kA)")
        
        if combo_current > base_current:
            return test_model, combo_current, top_names, combo_data
        else:
            print(f"   ⚠️ Комбинация не улучшила результат")
    
    return None, base_current, [], combo_data

def create_max_current_configuration(model, sc_results, target_breaker_id):
    """Создание конфигурации для максимального тока"""
    print("\n🔧 СОЗДАНИЕ КОНФИГУРАЦИИ МАКСИМАЛЬНОГО ТОКА")
    
    model_copy = deepcopy(model)
    all_breakers = find_breakers(model)
    
    # Находим ВСЕ выключатели, которые увеличивают ток
    increasing_breakers = []
    for breaker_id, data in sc_results.items():
        if data["improvement"] > 0.0001:  # Даже небольшое улучшение
            increasing_breakers.append((breaker_id, data["name"], data["short_circuit_current"], data["improvement"]))
    
    # Сортируем по улучшению
    increasing_breakers.sort(key=lambda x: x[3], reverse=True)
    
    breakers_to_disable = set()
    disabled_names = []
    
    if increasing_breakers:
        print("🎯 ОТКЛЮЧАЕМ ВСЕ ВЫКЛЮЧАТЕЛИ, УВЕЛИЧИВАЮЩИЕ ТОК:")
        
        for i, (breaker_id, name, current, improvement) in enumerate(increasing_breakers, 1):
            print(f"   {i}. ❌ {name}: +{improvement:.6f} kA")
            breakers_to_disable.add(breaker_id)
            disabled_names.append(name)
    else:
        print("ℹ️ Не найдено выключателей, увеличивающих ток")
        # Отключаем выключатели с наименьшим отрицательным влиянием
        all_breakers_sorted = sorted(sc_results.items(), 
                                   key=lambda x: x[1]["improvement"], 
                                   reverse=True)
        for i, (breaker_id, data) in enumerate(all_breakers_sorted[:3], 1):
            if data["improvement"] > -0.1:  # Не слишком сильно уменьшают ток
                print(f"   {i}. 🔄 {data['name']}: {data['improvement']:+.6f} kA")
                breakers_to_disable.add(breaker_id)
                disabled_names.append(data['name'])
    
    # Применяем отключения
    breakers_disabled = 0
    for breaker_id, breaker_name in all_breakers:
        if breaker_id in breakers_to_disable and breaker_id != target_breaker_id:
            el = model_copy.get("elements", {}).get(breaker_id)
            if el:
                try:
                    if "states" in el and isinstance(el["states"], list) and len(el["states"]) > 0:
                        el["states"][0].update({"AisClosed": False, "BisClosed": False, "CisClosed": False})
                    else:
                        el["AisClosed"] = el["BisClosed"] = el["CisClosed"] = False
                    print(f"   ✅ Отключен {breaker_name}")
                    breakers_disabled += 1
                except Exception as e:
                    print(f"   ⚠️ Ошибка отключения {breaker_name}: {e}")
    
    print(f"🎯 Итог: отключено {breakers_disabled} выключателей")
    
    max_config_data = {
        "model": model_copy,
        "disabled_breakers": disabled_names,
        "short_circuit_current": 0.0  # Будет рассчитано позже
    }
    
    return model_copy, max_config_data

def print_top_configurations(sc_results, combo_data, max_config_data, target_base_current, target_breaker):
    """Вывод топ-10 конфигураций с максимальными и минимальными токами"""
    print("\n" + "="*60)
    print("🏆 ТОП-10 КОНФИГУРАЦИЙ ПО ТОКУ КЗ")
    print("="*60)
    
    # Собираем все конфигурации
    all_configs = []
    
    # Базовая конфигурация (все включено)
    all_configs.append({
        "name": "БАЗОВАЯ (все включено)",
        "disabled_breakers": [],
        "short_circuit_current": target_base_current,
        "improvement": 0.0
    })
    
    # Одиночные отключения
    for breaker_id, data in sc_results.items():
        all_configs.append({
            "name": f"ОТКЛЮЧЕН {data['name']}",
            "disabled_breakers": data['disabled_breakers'],
            "short_circuit_current": data['short_circuit_current'],
            "improvement": data['improvement']
        })
    
    # Комбинационные отключения (если есть)
    if combo_data and combo_data.get("short_circuit_current", 0) > 0:
        all_configs.append({
            "name": f"КОМБИНАЦИЯ: {', '.join(combo_data['disabled_breakers'])}",
            "disabled_breakers": combo_data['disabled_breakers'],
            "short_circuit_current": combo_data['short_circuit_current'],
            "improvement": combo_data['short_circuit_current'] - target_base_current
        })
    
    # Максимальная конфигурация (если уже рассчитана)
    if max_config_data.get("short_circuit_current", 0) > 0:
        disabled_count = len(max_config_data['disabled_breakers'])
        all_configs.append({
            "name": f"МАКСИМАЛЬНАЯ ({disabled_count} выключателей)",
            "disabled_breakers": max_config_data['disabled_breakers'],
            "short_circuit_current": max_config_data['short_circuit_current'],
            "improvement": max_config_data['short_circuit_current'] - target_base_current
        })
    
    # Сортируем по току (убывание)
    all_configs.sort(key=lambda x: x["short_circuit_current"], reverse=True)
    
    print("📈 МАКСИМАЛЬНЫЕ ТОКИ:")
    print("   №  | Ток КЗ, kA | Изменение  | Конфигурация")
    print("   " + "-" * 85)
    
    for i, config in enumerate(all_configs[:10], 1):
        current = config["short_circuit_current"]
        improvement = config["improvement"]
        
        # Форматируем улучшение с правильным знаком
        if improvement > 0:
            improvement_str = f"+{improvement:.6f}"
        elif improvement < 0:
            improvement_str = f"{improvement:.6f}"  # Уже будет с минусом
        else:
            improvement_str = " 0.000000"
        
        if len(config["disabled_breakers"]) == 0:
            config_desc = "БАЗОВАЯ (все включено)"
        elif len(config["disabled_breakers"]) == 1:
            config_desc = f"Отключен {config['disabled_breakers'][0]}"
        else:
            config_desc = f"Отключены: {', '.join(config['disabled_breakers'][:3])}"
            if len(config["disabled_breakers"]) > 3:
                config_desc += f" ... (+{len(config['disabled_breakers']) - 3})"
        
        print(f"   {i:2d} | {current:10.6f} | {improvement_str:>10} | {config_desc}")
    
    # Минимальные токи (исключая нулевые)
    non_zero_configs = [c for c in all_configs if c["short_circuit_current"] > 1e-6]
    if len(non_zero_configs) > 1:
        min_configs = sorted(non_zero_configs, key=lambda x: x["short_circuit_current"])[:10]
        
        print(f"\n📉 МИНИМАЛЬНЫЕ ТОКИ (ненулевые):")
        print("   №  | Ток КЗ, kA | Изменение  | Конфигурация")
        print("   " + "-" * 85)
        
        for i, config in enumerate(min_configs, 1):
            current = config["short_circuit_current"]
            improvement = config["improvement"]
            
            # Форматируем улучшение с правильным знаком
            if improvement > 0:
                improvement_str = f"+{improvement:.6f}"
            elif improvement < 0:
                improvement_str = f"{improvement:.6f}"
            else:
                improvement_str = " 0.000000"
            
            if len(config["disabled_breakers"]) == 0:
                config_desc = "БАЗОВАЯ (все включено)"
            elif len(config["disabled_breakers"]) == 1:
                config_desc = f"Отключен {config['disabled_breakers'][0]}"
            else:
                config_desc = f"Отключены: {', '.join(config['disabled_breakers'][:3])}"
                if len(config["disabled_breakers"]) > 3:
                    config_desc += f" ... (+{len(config['disabled_breakers']) - 3})"
            
            print(f"   {i:2d} | {current:10.6f} | {improvement_str:>10} | {config_desc}")
    
    # Статистика
    total_configs = len(all_configs)
    max_current = all_configs[0]["short_circuit_current"]
    min_nonzero_current = min([c["short_circuit_current"] for c in all_configs if c["short_circuit_current"] > 1e-6])
    zero_current_configs = len([c for c in all_configs if c["short_circuit_current"] <= 1e-6])
    
    print(f"\n📊 СТАТИСТИКА:")
    print(f"   • Всего проанализировано конфигураций: {total_configs}")
    print(f"   • Максимальный ток: {max_current:.6f} kA")
    print(f"   • Минимальный ненулевой ток: {min_nonzero_current:.6f} kA")
    print(f"   • Конфигураций с нулевым током: {zero_current_configs}")
    print(f"   • Диапазон изменения тока: {max_current - min_nonzero_current:.6f} kA")

# ----------------- ОСНОВНАЯ ФУНКЦИЯ -----------------

def calculate_tkz_guaranteed(target_breaker=None, model_path="model4.json"):
    """ГАРАНТИРОВАННЫЙ анализ для максимального тока КЗ"""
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
    name2id = {name: bid for bid, name in all_breakers}

    if not target_breaker or target_breaker not in name2id:
        print("❌ Укажите корректный целевой выключатель")
        print("   Доступные выключатели:", [name for name in name2id.keys()])
        return
    
    target_breaker_id = name2id[target_breaker]
    print(f"🎯 Анализ выключателя: {target_breaker} (id={target_breaker_id})")

    # 1. БАЗОВЫЙ РАСЧЕТ
    print("\n" + "="*60)
    print("🔰 БАЗОВЫЙ РАСЧЕТ")
    print("="*60)
    
    base_result = do_tkzf_fast(session, model, max_retries=3, retry_delay=5)
    if not base_result:
        print("❌ Базовый расчет не удался")
        return
    
    base_currents = extract_currents(base_result)
    target_base_current = base_currents.get(target_breaker_id, (0.0, 0.0))[0]
    print(f"📍 Ток через {target_breaker} в базовом режиме: {target_base_current:.6f} kA")

    # 2. ПОИСК ВСЕХ ПОТЕНЦИАЛЬНЫХ ВЫКЛЮЧАТЕЛЕЙ
    print("\n" + "="*60)
    print("🎯 КОМПЛЕКСНЫЙ ПОИСК")
    print("="*60)
    
    candidate_breakers = find_all_potential_breakers(model, target_breaker_id, base_currents)
    
    if len(candidate_breakers) <= 1:
        print("❌ Недостаточно выключателей для анализа")
        return

    # 3. ВСЕСТОРОННИЙ АНАЛИЗ
    sc_results, target_base_current = comprehensive_single_analysis(
        session, model, target_breaker_id, candidate_breakers)
    
    if not sc_results:
        print("❌ Не удалось получить результаты анализа")
        return

    # 4. ПРИНУДИТЕЛЬНОЕ ТЕСТИРОВАНИЕ КОМБИНАЦИЙ
    combo_config, combo_current, combo_names, combo_data = force_combination_testing(
        session, model, target_breaker_id, sc_results, target_base_current)

    # 5. СОЗДАНИЕ КОНФИГУРАЦИИ МАКСИМАЛЬНОГО ТОКА
    max_config, max_config_data = create_max_current_configuration(model, sc_results, target_breaker_id)
    max_result = do_tkzf_fast(session, max_config, max_retries=3, retry_delay=5)
    
    max_current = target_base_current
    if max_result:
        max_currents = extract_currents(max_result)
        max_current = max_currents.get(target_breaker_id, (0.0, 0.0))[0]
        max_config_data["short_circuit_current"] = max_current

    # 6. ВЫБОР ЛУЧШЕЙ КОНФИГУРАЦИИ
    print("\n" + "="*60)
    print("🏆 ФИНАЛЬНЫЕ РЕЗУЛЬТАТЫ")
    print("="*60)
    
    # Сравниваем все подходы
    configs = [
        ("Базовая", None, target_base_current),
        ("Максимальная", max_config, max_current),
    ]
    
    if combo_config and combo_current > target_base_current:
        configs.append(("Комбинационная", combo_config, combo_current))
        combo_data["short_circuit_current"] = combo_current
    
    # Сортируем по току
    configs.sort(key=lambda x: x[2], reverse=True)
    
    best_name, best_config, best_current = configs[0]
    improvement = best_current - target_base_current
    improvement_percent = (improvement / target_base_current * 100) if target_base_current > 1e-6 else 0
    
    print(f"🎯 Базовый ток: {target_base_current:.6f} kA")
    print(f"🚀 Лучший ток ({best_name}): {best_current:.6f} kA")
    print(f"📈 Увеличение: {improvement:+.6f} kA ({improvement_percent:+.2f}%)")
    
    # Анализ эффективности
    if improvement_percent > 2.0:
        print("💪 ПРЕВОСХОДНАЯ ЭФФЕКТИВНОСТЬ: Увеличение > 2%")
    elif improvement_percent > 1.0:
        print("💪 ВЫСОКАЯ ЭФФЕКТИВНОСТЬ: Увеличение > 1%")
    elif improvement_percent > 0.5:
        print("✅ ХОРОШАЯ ЭФФЕКТИВНОСТЬ: Увеличение > 0.5%")
    elif improvement_percent > 0.1:
        print("👍 УМЕРЕННАЯ ЭФФЕКТИВНОСТЬ: Увеличение > 0.1%")
    else:
        print("🔍 МИНИМАЛЬНОЕ УВЕЛИЧЕНИЕ")
    
    # 7. ВЫВОД ТОП-10 КОНФИГУРАЦИЙ
    print_top_configurations(sc_results, combo_data, max_config_data, target_base_current, target_breaker)
    
    # Детальный анализ влияния
    print(f"\n📊 АНАЛИЗ ВЛИЯНИЯ ВЫКЛЮЧАТЕЛЕЙ:")
    
    increasing = [(bid, data) for bid, data in sc_results.items() if data["improvement"] > 0.0001]
    decreasing = [(bid, data) for bid, data in sc_results.items() if data["improvement"] < -0.0001]
    
    if increasing:
        print(f"📈 УВЕЛИЧИВАЮТ ТОК:")
        for breaker_id, data in sorted(increasing, key=lambda x: x[1]["improvement"], reverse=True)[:10]:
            print(f"   ✅ {data['name']}: +{data['improvement']:.6f} kA")
    
    if decreasing:
        print(f"📉 УМЕНЬШАЮТ ТОК:")
        for breaker_id, data in sorted(decreasing, key=lambda x: x[1]["improvement"])[:10]:
            print(f"   ❌ {data['name']}: {data['improvement']:+.6f} kA")
    
    t_exec = time.time() - start_time
    print(f"\n⏱ Общее время выполнения: {t_exec:.1f} сек")
    print(f"🎯 Проанализировано выключателей: {len(candidate_breakers)}")

# ----------------- CLI -----------------

def main():
    parser = argparse.ArgumentParser(description="ГАРАНТИРОВАННЫЙ анализ токов КЗ через выключатель")
    parser.add_argument("--breaker", required=True, help="Целевой выключатель (Name)")
    parser.add_argument("--model", default="model4.json", help="JSON модели")
    
    args = parser.parse_args()
    
    calculate_tkz_guaranteed(
        target_breaker=args.breaker,
        model_path=args.model
    )

if __name__ == "__main__":
    main()