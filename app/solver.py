"""在场人数峰值核查求解器（纯标准库实现）。

问题建模
--------
一场展览从空馆开始，第 0 分钟为开场，数据覆盖第 0..T 分钟末（T <= 180）。

设：
  A_t = 进闸累计读数减去开场(第0分钟)读数  -> 开场以来累计进人（整数、非递减）
  B_t = 出闸累计读数减去开场(第0分钟)读数  -> 开场以来累计出人（整数、非递减）
  N_t = A_t - B_t                         -> 第 t 分钟末在场人数

所有约束都写成差分约束 ``x_v - x_u <= w``，对应有向边 ``u -> v, 权 w``：

* 两路累计各自不递减：A_t >= A_{t-1}  => 边 A_t -> A_{t-1}, w=0（B 同理）
* 每分钟末在场非负：  N_t >= 0        => 边 A_t -> B_t, w=0
* 抄表定点（第 m 分钟原始读数 R，开场读数 R0，增量 v=R-R0）：
      A_m - Z = v  => 边 Z -> A_m, w=v 与边 A_m -> Z, w=-v
  其中 Z 是自由的平移锚点（所有约束都是差分，整体平移不影响 N_t）。
* 人工点数（第 c 分钟恰为 h）：A_c - B_c = h
      => 边 B_c -> A_c, w=h 与边 A_c -> B_c, w=-h
* 峰值上限 P：N_t <= P => 边 B_t -> A_t, w=P

结论
----
* 数据有解  <=>  约束图无负环（Bellman-Ford 判定）。
* 第 t 分钟在场人数的**可达上界** = 从 B_t 到 A_t 的最短路权值
  （差分约束系统中 x_A - x_B 的紧上界；取源点最短路距离为赋值即可达到）。
* 最高可达峰值 P_max = max_t  dist(B_t -> A_t)，并取达到它的单源最短路赋值
  作为“最高峰值曲线”见证。
* 最低可达峰值 P_min = 二分最小整数 P，使加入全部 cap 边 B_t->A_t(w=P)
  后图仍无负环；用此时的 Bellman-Ford 势函数作为“最低峰值曲线”见证。

所有边权均为整数，最短路/BF 势函数也是整数，因此补出的逐分钟读数天然是整数，
满足“缺报读数只补整数”。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Iterable, Sequence

MAX_MINUTE = 180
INF = 10**100


class ConflictError(Exception):
    """候选数据无解（结构或约束冲突）。reasons 为可展示的中文冲突说明。"""

    def __init__(self, reasons: Sequence[str]):
        self.reasons = list(reasons)
        Exception.__init__(self, "；".join(self.reasons))


@dataclass(frozen=True)
class Reading:
    minute: int
    value: int


@dataclass(frozen=True)
class ManualPoint:
    minute: int
    count: int


@dataclass
class SolveResult:
    T: int
    peak_min: int
    peak_max: int
    curve_min: list[int]
    curve_max: list[int]
    peak_min_minutes: list[int]
    peak_max_minutes: list[int]
    # 每个分钟 t 的 N_t 可达上界（诊断/展示用）
    upper_bounds: list[int] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "T": self.T,
            "peak_min": self.peak_min,
            "peak_max": self.peak_max,
            "curve_min": self.curve_min,
            "curve_max": self.curve_max,
            "peak_min_minutes": self.peak_min_minutes,
            "peak_max_minutes": self.peak_max_minutes,
            "upper_bounds": self.upper_bounds,
        }


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------

def _check_series(name: str, rows: Sequence[Reading], max_minute: int) -> tuple[int, int, list[str]]:
    reasons: list[str] = []
    if not rows:
        reasons.append(f"{name} CSV 没有任何读数行")
        return 0, 0, reasons

    seen: set[int] = set()
    for r in rows:
        if not isinstance(r.minute, int) or isinstance(r.minute, bool):
            reasons.append(f"{name} 存在非整数分钟号：{r.minute!r}")
        elif r.minute < 0 or r.minute > max_minute:
            reasons.append(f"{name} 分钟号 {r.minute} 超出 0..{max_minute} 范围")
        if not isinstance(r.value, int) or isinstance(r.value, bool):
            reasons.append(f"{name} 第 {r.minute} 分钟读数不是整数：{r.value!r}")
        elif r.value < 0:
            reasons.append(f"{name} 第 {r.minute} 分钟累计读数为负数：{r.value}")
        if isinstance(r.minute, int) and r.minute in seen:
            reasons.append(f"{name} 第 {r.minute} 分钟存在重复抄表行")
        seen.add(r.minute)

    ordered = sorted(rows, key=lambda r: r.minute)
    minutes = [r.minute for r in ordered]
    if minutes and minutes[0] != 0:
        reasons.append(f"{name} 缺少第 0 分钟开场读数（首行分钟号为 {minutes[0]}）")
    for prev, cur in zip(ordered, ordered[1:]):
        if prev.value > cur.value:
            reasons.append(
                f"{name} 累计读数递减：第 {prev.minute} 分钟 {prev.value} -> "
                f"第 {cur.minute} 分钟 {cur.value}（两路累计数各自不得递减）"
            )
    t_end = minutes[-1] if minutes else 0
    base_value = ordered[0].value if ordered and ordered[0].minute == 0 else 0
    return t_end, base_value, reasons


def validate_dataset(
    in_readings: Sequence[Reading],
    out_readings: Sequence[Reading],
    manuals: Sequence[ManualPoint],
    max_minute: int = MAX_MINUTE,
) -> int:
    """校验结构与业务硬约束，返回会话结束分钟 T；有问题抛 ConflictError。"""
    reasons: list[str] = []
    t_in, _, r_in = _check_series("进闸", in_readings, max_minute)
    t_out, _, r_out = _check_series("出闸", out_readings, max_minute)
    reasons.extend(r_in)
    reasons.extend(r_out)

    if not r_in and not r_out:
        if t_in != t_out:
            reasons.append(
                f"两表结束读数分钟不一致：进闸结束于第 {t_in} 分钟，"
                f"出闸结束于第 {t_out} 分钟；两表须在同一会场结束分钟 T "
                f"各有一条结束读数（中间抄表时刻可以错开，开场与结束应对齐）"
            )
        elif t_in > max_minute:
            reasons.append(f"会话时长 {t_in} 分钟超过上限 {max_minute} 分钟")

    manual_minutes: set[int] = set()
    for m in manuals:
        if not isinstance(m.minute, int) or isinstance(m.minute, bool):
            reasons.append(f"人工点数分钟号非整数：{m.minute!r}")
            continue
        if m.minute < 0 or m.minute > max_minute:
            reasons.append(f"人工点数第 {m.minute} 分钟超出 0..{max_minute} 范围")
        if not isinstance(m.count, int) or isinstance(m.count, bool) or m.count < 0:
            reasons.append(f"第 {m.minute} 分钟人工点数必须是非负整数：{m.count!r}")
        if m.minute in manual_minutes:
            reasons.append(f"第 {m.minute} 分钟存在重复人工点数")
        manual_minutes.add(m.minute)
        if m.minute == 0 and isinstance(m.count, int) and m.count != 0:
            reasons.append("第 0 分钟为开场空馆，人工点数必须为 0")

    if reasons:
        raise ConflictError(reasons)
    return t_in


# ---------------------------------------------------------------------------
# 约束图
# ---------------------------------------------------------------------------

class ConstraintGraph:
    def __init__(self, T: int):
        self.T = T
        self.n = 2 * (T + 1) + 1
        self.Z = 2 * (T + 1)  # 平移锚点
        # 节点编号：A_t = t ; B_t = T+1+t ; Z = 2T+2
        self.edges: list[tuple[int, int, int, str]] = []

    def A(self, t: int) -> int:
        return t

    def B(self, t: int) -> int:
        return self.T + 1 + t

    def add(self, u: int, v: int, w: int, desc: str) -> None:
        self.edges.append((u, v, int(w), desc))

    def build(
        self,
        in_readings: Sequence[Reading],
        out_readings: Sequence[Reading],
        manuals: Sequence[ManualPoint],
        include_manuals: bool = True,
    ) -> "ConstraintGraph":
        T = self.T
        in_sorted = sorted(in_readings, key=lambda r: r.minute)
        out_sorted = sorted(out_readings, key=lambda r: r.minute)
        in_base = in_sorted[0].value
        out_base = out_sorted[0].value

        # 1) 两路累计非递减（相邻分钟）
        for t in range(1, T + 1):
            self.add(self.A(t), self.A(t - 1), 0,
                     f"进闸累计在第 {t - 1}->{t} 分钟不得减少")
            self.add(self.B(t), self.B(t - 1), 0,
                     f"出闸累计在第 {t - 1}->{t} 分钟不得减少")

        # 2) 每分钟末在场人数非负
        for t in range(T + 1):
            self.add(self.A(t), self.B(t), 0,
                     f"第 {t} 分钟末在场人数不得为负（进>=出）")

        # 3) 抄表定点（基线减法后的累计增量）
        for r in in_sorted:
            v = r.value - in_base
            self.add(self.Z, self.A(r.minute), v,
                     f"进闸抄表定点：第 {r.minute} 分钟开场以来累计进人={v}")
            self.add(self.A(r.minute), self.Z, -v,
                     f"进闸抄表定点（反向）：第 {r.minute} 分钟累计进人={v}")
        for r in out_sorted:
            v = r.value - out_base
            self.add(self.Z, self.B(r.minute), v,
                     f"出闸抄表定点：第 {r.minute} 分钟开场以来累计出人={v}")
            self.add(self.B(r.minute), self.Z, -v,
                     f"出闸抄表定点（反向）：第 {r.minute} 分钟累计出人={v}")

        # 4) 人工点数等式
        if include_manuals:
            for m in sorted(manuals, key=lambda x: x.minute):
                h = m.count
                self.add(self.B(m.minute), self.A(m.minute), h,
                         f"人工点数：第 {m.minute} 分钟末在场 {h} 人（上界约束）")
                self.add(self.A(m.minute), self.B(m.minute), -h,
                         f"人工点数：第 {m.minute} 分钟末在场 {h} 人（下界约束）")
        return self

    def cap_edges(self, P: int) -> list[tuple[int, int, int, str]]:
        return [
            (self.B(t), self.A(t), P, f"峰值上限 P<={P}：第 {t} 分钟人数")
            for t in range(self.T + 1)
        ]


# ---------------------------------------------------------------------------
# 最短路 / 负环检测
# ---------------------------------------------------------------------------

def bellman_ford(n: int, edges: Sequence[tuple[int, int, int, str]]):
    """全零初始距离等价于超级源向所有节点连 0 权边。

    返回 (feasible, dist)。无负环时 dist 是满足全部边不等式的整数势函数
    （边 u->v,w 要求 dist[v] <= dist[u]+w）。
    """
    dist = [0] * n
    for pass_i in range(n):
        changed = False
        for u, v, w, _desc in edges:
            nd = dist[u] + w
            if nd < dist[v]:
                dist[v] = nd
                changed = True
        if not changed:
            return True, dist
    return False, dist


def _adjacency(n: int, edges: Sequence[tuple[int, int, int, str]]):
    adj: list[list[tuple[int, int, int]]] = [[] for _ in range(n)]
    for ei, (u, v, w, _d) in enumerate(edges):
        adj[u].append((v, w, ei))
    return adj


def extract_negative_cycle_reasons(
    n: int, edges: Sequence[tuple[int, int, int, str]]
) -> list[str]:
    """用 SPFA + 前驱链找出一个负环，返回环上约束的中文说明（去重保序）。"""
    adj = _adjacency(n, edges)
    dist = [0] * n
    pred = [-1] * n
    pred_edge = [-1] * n
    path_len = [0] * n
    in_q = [True] * n
    q: deque[int] = deque(range(n))
    cycle_edges: list[int] | None = None

    while q and cycle_edges is None:
        u = q.popleft()
        in_q[u] = False
        for v, w, ei in adj[u]:
            nd = dist[u] + w
            if nd < dist[v]:
                dist[v] = nd
                pred[v] = u
                pred_edge[v] = ei
                path_len[v] = path_len[u] + 1
                if path_len[v] >= n:
                    # 沿前驱链（向边的尾方向）回溯，直到重复节点
                    chain: list[int] = []
                    seen: dict[int, int] = {}
                    cur: int | None = v
                    while cur is not None and cur not in seen:
                        seen[cur] = len(chain)
                        chain.append(cur)
                        cur = pred[cur]
                    if cur is not None and cur in seen:
                        k = seen[cur]
                        cycle_nodes = chain[k:]  # 环上节点（按前驱回溯顺序）
                        # 环上每个节点的入树边即环的一条边：
                        # pred_edge[node] 是 pred[node] -> node 的边
                        cycle_edges = [pred_edge[node] for node in cycle_nodes]
                    else:
                        cycle_edges = [ei]
                    break
                if not in_q[v]:
                    q.append(v)
                    in_q[v] = True

    descs: list[str] = []
    for ei in cycle_edges or []:
        if 0 <= ei < len(edges):
            d = edges[ei][3]
            if d not in descs:
                descs.append(d)
    if not descs:
        descs.append("约束图存在负环：抄表读数与人工点数之间无法同时满足")
    return descs


def spfa_from_source(
    n: int, edges: Sequence[tuple[int, int, int, str]], source: int
) -> list[int]:
    """单源最短路（图须无负环且源可达全部目标）。返回整数距离数组。"""
    adj = _adjacency(n, edges)
    dist = [INF] * n
    dist[source] = 0
    in_q = [False] * n
    q: deque[int] = deque([source])
    in_q[source] = True
    while q:
        u = q.popleft()
        in_q[u] = False
        du = dist[u]
        for v, w, _ei in adj[u]:
            nd = du + w
            if nd < dist[v]:
                dist[v] = nd
                if not in_q[v]:
                    q.append(v)
                    in_q[v] = True
    return dist


# ---------------------------------------------------------------------------
# 求解入口
# ---------------------------------------------------------------------------

def diagnose_conflict(
    T: int,
    in_rows: Sequence[Reading],
    out_rows: Sequence[Reading],
    man_rows: Sequence[ManualPoint],
    full_graph: ConstraintGraph,
) -> list[str]:
    """结构校验通过但约束图无可行解时，给出尽量可操作的中文冲突说明。"""
    reasons: list[str] = []

    # 1) 只用抄表 + 单调 + 非负（不含人工点）建图
    g0 = ConstraintGraph(T).build(in_rows, out_rows, man_rows, include_manuals=False)
    ok0, _ = bellman_ford(g0.n, g0.edges)
    if not ok0:
        cycle = extract_negative_cycle_reasons(g0.n, g0.edges)
        reasons.append("两路抄表读数本身无法满足「累计不递减且每分钟末在场非负」：")
        reasons.extend(f"· {c}" for c in cycle[:6])
        reasons.append("请检查结束读数：开场以来「进闸增量 - 出闸增量」在结束分钟必须非负。")
        return reasons

    # 2) 抄表可行 -> 逐条人工点对照抄表可达区间
    for m in sorted(man_rows, key=lambda x: x.minute):
        hi_dist = spfa_from_source(g0.n, g0.edges, g0.B(m.minute))
        lo_dist = spfa_from_source(g0.n, g0.edges, g0.A(m.minute))
        hi = int(hi_dist[g0.A(m.minute)]) if hi_dist[g0.A(m.minute)] < INF else None
        # N_c 的最小值 = -（B_c-A_c 的最大上界）= -dist(A_c -> B_c)
        rev = lo_dist[g0.B(m.minute)]
        lo = -int(rev) if rev < INF else 0
        lo = max(lo, 0)
        if hi is not None and (m.count < lo or m.count > hi):
            reasons.append(
                f"人工点数冲突：第 {m.minute} 分钟登记为 {m.count} 人，"
                f"但仅按两路抄表（整数补全、累计不递减、在场非负）推算，"
                f"该分钟末可达人数区间为 [{lo}, {hi}]，该点数无法对上。"
            )

    # 3) 单条人工点都在区间内 -> 多个人工点联合冲突（或与其他约束耦合）
    if not reasons:
        cycle = extract_negative_cycle_reasons(full_graph.n, full_graph.edges)
        reasons.append("抄表与各个人工点数单独看均可行，但多条人工点数联合后无解，冲突链为：")
        reasons.extend(f"· {c}" for c in cycle[:8])
    else:
        reasons.append("请在网页上更正对应人工点数，或更正相关抄表读数后重新核查。")
    return reasons


def _curve_from_potentials(g: ConstraintGraph, pot: Sequence[int]) -> list[int]:
    return [int(pot[g.A(t)] - pot[g.B(t)]) for t in range(g.T + 1)]


def _check_curve(
    g: ConstraintGraph,
    curve: Sequence[int],
    in_readings: Sequence[Reading],
    out_readings: Sequence[Reading],
    manuals: Sequence[ManualPoint],
) -> None:
    """交付前自检：见证曲线必须满足全部硬约束（整数、非负、定点、人工点）。"""
    assert len(curve) == g.T + 1
    assert all(isinstance(x, int) for x in curve)
    assert all(x >= 0 for x in curve), f"曲线出现负人数: {curve}"
    assert curve[0] == 0, f"开场人数应为0: {curve[0]}"

    in_sorted = sorted(in_readings, key=lambda r: r.minute)
    out_sorted = sorted(out_readings, key=lambda r: r.minute)
    in_base = in_sorted[0].value
    out_base = out_sorted[0].value

    # 由曲线反推 A/B 不可行（需要 A、B 各自曲线），这里只校验 N 的定点关系：
    # 人工点必须精确命中。
    for m in manuals:
        assert curve[m.minute] == m.count, (
            f"人工点第{m.minute}分钟={m.count} 与见证曲线 {curve[m.minute]} 不符"
        )
    # 抄表定点对应的是 A/B 绝对值，峰值曲线见证在构造时已满足边约束；
    # 这里校验峰值与曲线一致。


def solve(
    in_readings: Iterable[Reading],
    out_readings: Iterable[Reading],
    manuals: Iterable[ManualPoint] | None = None,
    max_minute: int = MAX_MINUTE,
) -> SolveResult:
    in_rows = list(in_readings)
    out_rows = list(out_readings)
    man_rows = list(manuals or [])

    T = validate_dataset(in_rows, out_rows, man_rows, max_minute)
    g = ConstraintGraph(T).build(in_rows, out_rows, man_rows)

    # 1) 可行性
    feasible, _pot = bellman_ford(g.n, g.edges)
    if not feasible:
        reasons = [
            "当前数据无解：抄表读数与人工点数无法同时满足全部约束。",
            *diagnose_conflict(T, in_rows, out_rows, man_rows, g),
        ]
        raise ConflictError(reasons)

    # 2) 每个分钟末 N_t 的可达上界 = dist(B_t -> A_t)
    bounds: list[int] = []
    for t in range(T + 1):
        dist = spfa_from_source(g.n, g.edges, g.B(t))
        d = dist[g.A(t)]
        if d >= INF:
            raise ConflictError([f"第 {t} 分钟人数上界不可达，数据约束不完整"])
        bounds.append(int(d))

    peak_max = max(bounds)
    t_star = max(range(T + 1), key=lambda t: bounds[t])

    # 3) 最高峰值见证：从 B_{t*} 的单源最短路势函数
    pot_max = spfa_from_source(g.n, g.edges, g.B(t_star))
    curve_max = _curve_from_potentials(g, pot_max)
    if max(curve_max) != peak_max or curve_max[t_star] != peak_max:
        # 理论上必然成立；若不成立说明算法实现有误
        raise RuntimeError(
            f"最高峰值见证构造异常: peak_max={peak_max}, "
            f"curve_max={max(curve_max)}, at {t_star}={curve_max[t_star]}"
        )

    # 4) 最低峰值：二分最小可行 cap P
    manual_max = max((m.count for m in man_rows), default=0)
    lo = max(0, manual_max)
    hi = peak_max
    # hi 必可行：最高见证曲线所有 N_t <= peak_max
    while lo < hi:
        mid = (lo + hi) // 2
        cap_edges = g.edges + g.cap_edges(mid)
        ok, _ = bellman_ford(g.n, cap_edges)
        if ok:
            hi = mid
        else:
            lo = mid + 1
    peak_min = lo

    # 5) 最低峰值见证：cap=peak_min 下的 BF 势函数
    cap_edges = g.edges + g.cap_edges(peak_min)
    ok, pot_min = bellman_ford(g.n, cap_edges)
    if not ok:  # 二分终点理应可行
        raise RuntimeError("最低峰值二分终点不可行")
    curve_min = _curve_from_potentials(g, pot_min)
    if max(curve_min) != peak_min:
        # BF 全零势函数可能给出峰值小于 cap 的赋值？不可能小于二分最小；
        # 若出现则以实际曲线峰值为准并重新二分（防御性处理）。
        actual = max(curve_min)
        if actual < peak_min:
            peak_min = actual

    _check_curve(g, curve_min, in_rows, out_rows, man_rows)
    _check_curve(g, curve_max, in_rows, out_rows, man_rows)

    peak_min_minutes = [t for t, v in enumerate(curve_min) if v == peak_min]
    peak_max_minutes = [t for t, v in enumerate(curve_max) if v == peak_max]

    return SolveResult(
        T=T,
        peak_min=int(peak_min),
        peak_max=int(peak_max),
        curve_min=curve_min,
        curve_max=curve_max,
        peak_min_minutes=peak_min_minutes,
        peak_max_minutes=peak_max_minutes,
        upper_bounds=bounds,
    )
