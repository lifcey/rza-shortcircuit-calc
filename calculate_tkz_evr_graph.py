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
import networkx as nx
from typing import Dict, List, Tuple, Set, Optional
import heapq
from dataclasses import dataclass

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

# ----------------- ГРАФОВЫЙ АНАЛИЗ -----------------

@dataclass
class GraphNode:
    """Узел графа сети"""
    id: str
    type: str
    name: str
    voltage_level: Optional[float] = None
    is_bus: bool = False
    is_source: bool = False

@dataclass
class GraphEdge:
    """Ребро графа сети"""
    from_node: str
    to_node: str
    breaker_id: Optional[str] = None
    breaker_name: Optional[str] = None
    impedance: Optional[complex] = None
    is_critical: bool = False

class PowerNetworkGraph:
    """Граф электрической сети"""
    
    def __init__(self, model):
        self.model = model
        self.graph = nx.Graph()
        self.nodes = {}
        self.edges = {}
        self.breakers = {}
        self.sources = set()
        self.buses = set()
        self._build_graph()
    
    def _build_graph(self):
        """Построение графа сети"""
        elems = self.model.get("elements", {})
        
        # Добавляем узлы
        for el_id, el in elems.items():
            if not isinstance(el, dict):
                continue
                
            el_type = el.get("Type", "").lower()
            el_name = el.get("Name", "")
            nodes = get_nodes_from_element(el)
            
            # Определяем тип узла
            is_bus = el_type in ["bus", "busbar", "bar", "node", "bussection"]
            is_source = el_type in ["system", "generator", "gen", "external", "network", "source"]
            
            # Создаем узлы графа
            for node_id in nodes:
                if node_id not in self.nodes:
                    self.nodes[node_id] = GraphNode(
                        id=str(node_id),
                        type=el_type,
                        name=el_name,
                        is_bus=is_bus,
                        is_source=is_source
                    )
                    self.graph.add_node(node_id)
                    
                    if is_bus:
                        self.buses.add(node_id)
                    if is_source:
                        self.sources.add(node_id)
        
        # Добавляем ребра через выключатели
        for el_id, el in elems.items():
            if not isinstance(el, dict) or el.get("Type") != "breaker":
                continue
                
            el_name = el.get("Name", "")
            nodes = get_nodes_from_element(el)
            
            if len(nodes) >= 2:
                # Выключатель соединяет узлы
                for i in range(len(nodes)):
                    for j in range(i + 1, len(nodes)):
                        from_node, to_node = nodes[i], nodes[j]
                        
                        edge_id = f"{from_node}-{to_node}"
                        edge = GraphEdge(
                            from_node=from_node,
                            to_node=to_node,
                            breaker_id=el_id,
                            breaker_name=el_name
                        )
                        
                        self.edges[edge_id] = edge
                        self.breakers[el_id] = edge
                        self.graph.add_edge(from_node, to_node, breaker_id=el_id)
    
    def find_critical_paths(self, target_breaker_id: str) -> List[List[str]]:
        """Найти критические пути к целевому выключателю"""
        target_nodes = get_nodes_from_element(self.model.get("elements", {}).get(target_breaker_id, {}))
        if not target_nodes:
            return []
        
        critical_paths = []
        
        # Находим пути от всех источников к целевому узлу
        for source_id in self.sources:
            for target_node in target_nodes:
                try:
                    paths = list(nx.all_simple_paths(self.graph, source_id, target_node, cutoff=10))
                    critical_paths.extend(paths)
                except nx.NetworkXNoPath:
                    continue
        
        # Сортируем по длине (короткие пути важнее)
        critical_paths.sort(key=len)
        return critical_paths[:20]  # Топ-20 путей
    
    def find_breakers_on_paths(self, critical_paths: List[List[str]]) -> Set[str]:
        """Найти выключатели на критических путях"""
        path_breakers = set()
        
        for path in critical_paths:
            for i in range(len(path) - 1):
                from_node, to_node = path[i], path[i + 1]
                edge_id = f"{from_node}-{to_node}"
                
                if edge_id in self.edges:
                    breaker_id = self.edges[edge_id].breaker_id
                    if breaker_id:
                        path_breakers.add(breaker_id)
        
        return path_breakers
    
    def calculate_node_centrality(self) -> Dict[str, float]:
        """Вычислить центральность узлов"""
        try:
            centrality = nx.betweenness_centrality(self.graph)
            return centrality
        except:
            return {}
    
    def find_cut_vertices(self) -> Set[str]:
        """Найти точки сочленения (узлы, при удалении которых граф распадается)"""
        try:
            cut_vertices = set(nx.articulation_points(self.graph))
            return cut_vertices
        except:
            return set()
    
    def get_breaker_importance_score(self, breaker_id: str) -> float:
        """Вычислить важность выключателя на основе графовых метрик"""
        if breaker_id not in self.breakers:
            return 0.0
        
        edge = self.breakers[breaker_id]
        from_node, to_node = edge.from_node, edge.to_node
        
        score = 0.0
        
        # Центральность узлов
        centrality = self.calculate_node_centrality()
        score += centrality.get(from_node, 0.0) * 0.3
        score += centrality.get(to_node, 0.0) * 0.3
        
        # Точки сочленения
        cut_vertices = self.find_cut_vertices()
        if from_node in cut_vertices or to_node in cut_vertices:
            score += 0.4
        
        return score

# ----------------- ЭВРИСТИЧЕСКИЕ АЛГОРИТМЫ -----------------

class HeuristicSearch:
    """Эвристический поиск оптимальных отключений"""
    
    def __init__(self, session, model, target_breaker_id, graph: PowerNetworkGraph):
        self.session = session
        self.model = model
        self.target_breaker_id = target_breaker_id
        self.graph = graph
        self.cache = {}
        self.best_solutions = []
    
    def genetic_algorithm_search(self, population_size: int = 20, generations: int = 10) -> List[Dict]:
        """Генетический алгоритм для поиска оптимальных комбинаций"""
        print("🧬 Генетический алгоритм поиска...")
        
        all_breakers = find_breakers(self.model)
        breaker_ids = [bid for bid, _ in all_breakers if bid != self.target_breaker_id]
        
        if len(breaker_ids) < 2:
            return []
        
        # Инициализация популяции
        population = self._initialize_population(breaker_ids, population_size)
        
        for generation in range(generations):
            print(f"   Поколение {generation + 1}/{generations}")
            
            # Оценка приспособленности
            fitness_scores = []
            for individual in population:
                fitness = self._evaluate_fitness(individual)
                fitness_scores.append((fitness, individual))
            
            # Сортировка по приспособленности
            fitness_scores.sort(reverse=True)
            
            # Отбор лучших особей
            elite_size = population_size // 4
            elite = [individual for _, individual in fitness_scores[:elite_size]]
            
            # Скрещивание и мутация
            new_population = elite.copy()
            while len(new_population) < population_size:
                parent1 = self._tournament_selection(fitness_scores)
                parent2 = self._tournament_selection(fitness_scores)
                child = self._crossover(parent1, parent2)
                child = self._mutate(child, breaker_ids)
                new_population.append(child)
            
            population = new_population
        
        # Возвращаем лучшие решения
        final_fitness = [(self._evaluate_fitness(ind), ind) for ind in population]
        final_fitness.sort(reverse=True)
        
        return [{"breakers": ind, "fitness": fit} for fit, ind in final_fitness[:5]]
    
    def _initialize_population(self, breaker_ids: List[str], size: int) -> List[List[str]]:
        """Инициализация популяции"""
        population = []
        
        # Добавляем пустую особь (все включено)
        population.append([])
        
        # Добавляем случайные комбинации
        for _ in range(size - 1):
            num_breakers = min(len(breaker_ids), max(1, len(breaker_ids) // 4))
            individual = list(set(breaker_ids[:num_breakers]))  # Упрощенная случайность
            population.append(individual)
        
        return population
    
    def _evaluate_fitness(self, individual: List[str]) -> float:
        """Оценка приспособленности особи"""
        if not individual:
            return 0.0
        
        # Кэширование результатов
        cache_key = tuple(sorted(individual))
        if cache_key in self.cache:
            return self.cache[cache_key]
        
        # Создаем модель с отключенными выключателями
        test_model = self._create_test_model(individual)
        
        # Запускаем расчет
        result = self._do_calculation(test_model)
        if not result:
            fitness = 0.0
        else:
            currents = self._extract_currents(result)
            target_current = currents.get(self.target_breaker_id, 0.0)
            fitness = target_current
        
        self.cache[cache_key] = fitness
        return fitness
    
    def _tournament_selection(self, fitness_scores: List[Tuple[float, List[str]]], tournament_size: int = 3) -> List[str]:
        """Турнирный отбор"""
        tournament = []
        for _ in range(tournament_size):
            idx = min(len(fitness_scores) - 1, int(len(fitness_scores) * 0.7))  # Предвзятость к лучшим
            tournament.append(fitness_scores[idx])
        
        tournament.sort(reverse=True)
        return tournament[0][1]
    
    def _crossover(self, parent1: List[str], parent2: List[str]) -> List[str]:
        """Скрещивание двух особей"""
        # Простое скрещивание: берем половину от каждого родителя
        child = []
        child.extend(parent1[:len(parent1)//2])
        child.extend(parent2[len(parent2)//2:])
        return list(set(child))  # Убираем дубликаты
    
    def _mutate(self, individual: List[str], all_breakers: List[str], mutation_rate: float = 0.1) -> List[str]:
        """Мутация особи"""
        if not individual or len(individual) == 0:
            return individual
        
        mutated = individual.copy()
        
        # Добавляем случайный выключатель
        if len(mutated) < len(all_breakers) // 2:
            available = [b for b in all_breakers if b not in mutated]
            if available:
                mutated.append(available[0])
        
        # Удаляем случайный выключатель
        if len(mutated) > 1:
            mutated.pop(0)
        
        return mutated
    
    def simulated_annealing_search(self, initial_temp: float = 100.0, cooling_rate: float = 0.95) -> Dict:
        """Алгоритм имитации отжига"""
        print("🔥 Алгоритм имитации отжига...")
        
        all_breakers = find_breakers(self.model)
        breaker_ids = [bid for bid, _ in all_breakers if bid != self.target_breaker_id]
        
        if not breaker_ids:
            return {"breakers": [], "fitness": 0.0}
        
        # Начальное решение (пустое - все включено)
        current_solution = []
        current_fitness = 0.0
        best_solution = current_solution.copy()
        best_fitness = current_fitness
        
        temperature = initial_temp
        iterations = 0
        max_iterations = 100
        
        while temperature > 1.0 and iterations < max_iterations:
            iterations += 1
            
            # Генерируем соседнее решение
            neighbor = self._generate_neighbor(current_solution, breaker_ids)
            neighbor_fitness = self._evaluate_fitness(neighbor)
            
            # Принимаем решение
            if neighbor_fitness > current_fitness:
                # Лучшее решение - принимаем
                current_solution = neighbor
                current_fitness = neighbor_fitness
                
                if current_fitness > best_fitness:
                    best_solution = current_solution.copy()
                    best_fitness = current_fitness
            else:
                # Хуже - принимаем с вероятностью
                delta = neighbor_fitness - current_fitness
                probability = math.exp(delta / temperature)
                
                if probability > 0.5:  # Упрощенная вероятность
                    current_solution = neighbor
                    current_fitness = neighbor_fitness
            
            # Охлаждение
            temperature *= cooling_rate
        
        return {"breakers": best_solution, "fitness": best_fitness}
    
    def _generate_neighbor(self, current: List[str], all_breakers: List[str]) -> List[str]:
        """Генерация соседнего решения"""
        neighbor = current.copy()
        
        if not neighbor:
            # Если пустое решение, добавляем один выключатель
            neighbor.append(all_breakers[0])
        else:
            # Случайно добавляем или удаляем выключатель
            if len(neighbor) < len(all_breakers) // 2:
                # Добавляем
                available = [b for b in all_breakers if b not in neighbor]
                if available:
                    neighbor.append(available[0])
            else:
                # Удаляем
                if neighbor:
                    neighbor.pop(0)
        
        return neighbor
    
    def graph_based_heuristic_search(self) -> List[Dict]:
        """Графовый эвристический поиск"""
        print("🕸️ Графовый эвристический поиск...")
        
        # Находим критические пути
        critical_paths = self.graph.find_critical_paths(self.target_breaker_id)
        path_breakers = self.graph.find_breakers_on_paths(critical_paths)
        
        print(f"   Найдено критических путей: {len(critical_paths)}")
        print(f"   Выключателей на путях: {len(path_breakers)}")
        
        # Вычисляем важность выключателей
        breaker_importance = {}
        for breaker_id in path_breakers:
            importance = self.graph.get_breaker_importance_score(breaker_id)
            breaker_importance[breaker_id] = importance
        
        # Сортируем по важности
        sorted_breakers = sorted(breaker_importance.items(), key=lambda x: x[1], reverse=True)
        
        # Тестируем комбинации важных выключателей
        results = []
        top_breakers = [bid for bid, _ in sorted_breakers[:10]]  # Топ-10
        
        for i in range(min(3, len(top_breakers))):
            for j in range(i + 1, min(6, len(top_breakers))):
                combination = [top_breakers[i], top_breakers[j]]
                fitness = self._evaluate_fitness(combination)
                results.append({"breakers": combination, "fitness": fitness})
        
        # Сортируем по приспособленности
        results.sort(key=lambda x: x["fitness"], reverse=True)
        return results[:5]
    
    def _create_test_model(self, breaker_ids: List[str]):
        """Создание тестовой модели с отключенными выключателями"""
        test_model = deepcopy(self.model)
        
        for breaker_id in breaker_ids:
            el = test_model.get("elements", {}).get(breaker_id)
            if el:
                try:
                    if "states" in el and isinstance(el["states"], list) and len(el["states"]) > 0:
                        el["states"][0].update({"AisClosed": False, "BisClosed": False, "CisClosed": False})
                    else:
                        el["AisClosed"] = el["BisClosed"] = el["CisClosed"] = False
                except:
                    pass
        
        return test_model
    
    def _do_calculation(self, model):
        """Выполнение расчета КЗ"""
        try:
            files = {"upload_file": ("model.json", json.dumps(model), "application/json")}
            params = {"precision": "low", "tolerance": 1e-4}
            resp = self.session.post("https://labrza.ru/api/v1/general/tkzf/calc", 
                                   files=files, params=params, timeout=30)
            resp.raise_for_status()
            return self._normalize_output(resp.json())
        except Exception as e:
            print(f"   ⚠️ Ошибка расчета: {e}")
            return None
    
    def _normalize_output(self, out):
        """Нормализация вывода API"""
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
    
    def _extract_currents(self, resp_map):
        """Извлечение токов из результатов"""
        res = {}
        for eid, dat in (resp_map.items() if isinstance(resp_map, dict) else []):
            best_mag = 0.0
            if isinstance(dat, dict) and "I" in dat:
                I = dat["I"]
                if isinstance(I, list) and len(I) > 0 and isinstance(I[0], (list, tuple)):
                    for pair in I:
                        try:
                            re, im = float(pair[0]), float(pair[1])
                            mag, _ = to_polar(re, im)
                            if mag > best_mag:
                                best_mag = mag
                        except:
                            continue
            res[eid] = best_mag
        return res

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

# ----------------- ОСНОВНАЯ ФУНКЦИЯ -----------------

def calculate_tkz_heuristic_graph(target_breaker=None, model_path="model4.json"):
    """Эвристический анализ с графовыми методами"""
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

    # 2. ПОСТРОЕНИЕ ГРАФА СЕТИ
    print("\n" + "="*60)
    print("🕸️ ПОСТРОЕНИЕ ГРАФА СЕТИ")
    print("="*60)
    
    try:
        network_graph = PowerNetworkGraph(model)
        print(f"✅ Граф построен: {len(network_graph.nodes)} узлов, {len(network_graph.edges)} ребер")
        print(f"   Источников: {len(network_graph.sources)}")
        print(f"   Шин: {len(network_graph.buses)}")
        print(f"   Выключателей: {len(network_graph.breakers)}")
    except Exception as e:
        print(f"❌ Ошибка построения графа: {e}")
        return

    # 3. ЭВРИСТИЧЕСКИЙ ПОИСК
    print("\n" + "="*60)
    print("🧠 ЭВРИСТИЧЕСКИЙ ПОИСК")
    print("="*60)
    
    heuristic_search = HeuristicSearch(session, model, target_breaker_id, network_graph)
    
    # Графовый поиск
    graph_results = heuristic_search.graph_based_heuristic_search()
    
    # Генетический алгоритм
    genetic_results = heuristic_search.genetic_algorithm_search(population_size=15, generations=8)
    
    # Имитация отжига
    annealing_result = heuristic_search.simulated_annealing_search(initial_temp=50.0, cooling_rate=0.9)
    
    # 4. АНАЛИЗ РЕЗУЛЬТАТОВ
    print("\n" + "="*60)
    print("🏆 АНАЛИЗ РЕЗУЛЬТАТОВ")
    print("="*60)
    
    all_results = []
    
    # Добавляем базовый результат
    all_results.append({
        "method": "БАЗОВЫЙ",
        "breakers": [],
        "fitness": target_base_current,
        "description": "Все выключатели включены"
    })
    
    # Добавляем графовые результаты
    for i, result in enumerate(graph_results):
        all_results.append({
            "method": f"ГРАФОВЫЙ-{i+1}",
            "breakers": result["breakers"],
            "fitness": result["fitness"],
            "description": f"Графовый анализ, комбинация {i+1}"
        })
    
    # Добавляем генетические результаты
    for i, result in enumerate(genetic_results):
        all_results.append({
            "method": f"ГЕНЕТИЧЕСКИЙ-{i+1}",
            "breakers": result["breakers"],
            "fitness": result["fitness"],
            "description": f"Генетический алгоритм, особь {i+1}"
        })
    
    # Добавляем результат отжига
    all_results.append({
        "method": "ОТЖИГ",
        "breakers": annealing_result["breakers"],
        "fitness": annealing_result["fitness"],
        "description": "Алгоритм имитации отжига"
    })
    
    # Сортируем по приспособленности
    all_results.sort(key=lambda x: x["fitness"], reverse=True)
    
    # Выводим топ-10 результатов
    print("📊 ТОП-10 РЕЗУЛЬТАТОВ:")
    print("   №  | Метод           | Ток КЗ, kA | Изменение  | Описание")
    print("   " + "-" * 90)
    
    for i, result in enumerate(all_results[:10], 1):
        current = result["fitness"]
        improvement = current - target_base_current
        improvement_str = f"+{improvement:.6f}" if improvement > 0 else f"{improvement:.6f}"
        
        breaker_names = []
        for bid in result["breakers"]:
            name = next((name for bid2, name in all_breakers if bid2 == bid), bid)
            breaker_names.append(name)
        
        if breaker_names:
            desc = f"Отключены: {', '.join(breaker_names[:2])}"
            if len(breaker_names) > 2:
                desc += f" (+{len(breaker_names)-2})"
        else:
            desc = result["description"]
        
        print(f"   {i:2d} | {result['method']:<15} | {current:10.6f} | {improvement_str:>10} | {desc}")
    
    # Лучший результат
    best_result = all_results[0]
    best_improvement = best_result["fitness"] - target_base_current
    best_improvement_percent = (best_improvement / target_base_current * 100) if target_base_current > 1e-6 else 0
    
    print(f"\n🎯 ЛУЧШИЙ РЕЗУЛЬТАТ:")
    print(f"   Метод: {best_result['method']}")
    print(f"   Ток: {best_result['fitness']:.6f} kA")
    print(f"   Улучшение: {best_improvement:+.6f} kA ({best_improvement_percent:+.2f}%)")
    
    if best_result["breakers"]:
        breaker_names = []
        for bid in best_result["breakers"]:
            name = next((name for bid2, name in all_breakers if bid2 == bid), bid)
            breaker_names.append(name)
        print(f"   Отключить: {', '.join(breaker_names)}")
    
    # Статистика методов
    print(f"\n📈 СТАТИСТИКА МЕТОДОВ:")
    method_stats = {}
    for result in all_results:
        method = result["method"].split("-")[0]
        if method not in method_stats:
            method_stats[method] = []
        method_stats[method].append(result["fitness"])
    
    for method, fitnesses in method_stats.items():
        avg_fitness = sum(fitnesses) / len(fitnesses)
        max_fitness = max(fitnesses)
        print(f"   {method}: средний={avg_fitness:.6f} kA, лучший={max_fitness:.6f} kA")
    
    t_exec = time.time() - start_time
    print(f"\n⏱ Общее время выполнения: {t_exec:.1f} сек")
    print(f"🎯 Проанализировано методов: {len(all_results)}")

# ----------------- CLI -----------------

def main():
    parser = argparse.ArgumentParser(description="Эвристический анализ токов КЗ с графовыми методами")
    parser.add_argument("--breaker", required=True, help="Целевой выключатель (Name)")
    parser.add_argument("--model", default="model4.json", help="JSON модели")
    
    args = parser.parse_args()
    
    calculate_tkz_heuristic_graph(
        target_breaker=args.breaker,
        model_path=args.model
    )

if __name__ == "__main__":
    main()
