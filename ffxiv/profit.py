"""수익 계산.

판매 예상가 — 보기마다 다르다
  · 서버별: min(그 서버 기간 중앙값, 그 서버 최저 매물)
  · 통합:   서버별로 거른 판매 기록을 모은 중앙값 (최저 매물은 안 씀 — 제일 싼 서버로 끌려 내려가니까)
  ※ 이상 거래·미끼 매물은 '그 서버' 중앙값 기준으로만 판단한다 (서버마다 시세 수준이 달라서)
재료 단가   = min(거래소 구매가 × (1 + 구매세), NPC 상점가, 직접 제작 원가)
              거래소 구매가는 싼 매물부터 필요 수량만큼 사들인 평균 단가
              직접 제작 원가는 하위 재료까지 재귀로 계산 (내 레벨로 가능한 레시피만)
개당 원가   = 재료비 합계 ÷ 레시피 결과물 개수
순수익      = 판매 예상가 × (1 − 판매세) − 개당 원가
수익률      = 순수익 ÷ 개당 원가

직접 실행하면 (python -m ffxiv.profit) 캐시된 시세로 상위 결과와 원가 내역을 출력합니다.
"""
import math
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .gamedata import CRYSTAL_UI_CATEGORY, can_craft_intermediate

KST = timezone(timedelta(hours=9), "KST")
BUNDLE_EDGES = [1, 5, 10, 20, 50, 99, 999]  # 묶음 크기 칸 나누는 기준 (최대 겹침 수까지만 쓴다)


def market_item_ids(gd, recipes):
    """시세가 필요한 아이템 ID: 완성품 + 재료 + 중간재료의 하위 재료까지.

    중간재료는 레벨과 상관없이 따라 내려가서, 사이드바에서 직업 레벨을 올려도 시세를 다시 받지 않게 한다.
    """
    targets = {}
    for r in recipes:
        targets.setdefault(r.result_id, []).append(r)
    ids, stack = set(), list(targets)
    while stack:
        iid = stack.pop()
        if iid in ids:
            continue
        ids.add(iid)
        subs = [r for r in gd.recipes_by_result.get(iid, [])
                if not (r.expert or r.specialist or r.stars)]
        for r in targets.get(iid, []) + subs:
            stack.extend(i for i, _ in r.ingredients)
    return sorted(i for i in ids if i in gd.items and gd.items[i].marketable)


@dataclass
class Stats:
    sale_count: int = 0
    sold_qty: int = 0
    median: float = None
    listing_count: int = 0
    min_listing: float = None
    last_upload: float = 0  # 초
    quiet_days: float = None  # 마지막 판매(기간 안) 뒤로 데이터 받은 시각까지 며칠째 안 팔렸나
    dropped: list = field(default_factory=list)  # 이상 거래로 뺀 판매 기록
    good_listings: list = field(default_factory=list)  # 미끼로 안 본 매물
    bait: list = field(default_factory=list)  # 미끼로 본 매물


GIL_MOVE_RATIO = 3000  # 딱 떨어지는 100만 길 넘는 판매가 원가의 몇 배 넘으면 길 옮기기 거래로 볼지
DC_ODD_RATIO = 10  # 한국 전체 판매가 가운데 값의 몇 배 넘으면 서버랑 상관없이 이상 거래로 볼지


def split_odd_sales(sales, ratio):
    """중앙값보다 ratio 배 넘게 비싸거나 1/ratio 보다 싼 거래를 이상 거래로 뺀다. (남긴 것, 뺀 것)

    판매가 3건 이상일 때만 따진다. ratio 가 0 이면 안 거른다.
    기준은 가운데 두 값 중 낮은 쪽 (정상 3건 + 비싼 3건일 때 비싼 쪽이 기준 되는 걸 막는다).
    """
    if not ratio or len(sales) < 3:
        return sales, []
    mid = statistics.median_low(s[0] for s in sales)
    kept = [s for s in sales if mid / ratio <= s[0] <= mid * ratio]
    return kept, [s for s in sales if s not in kept]


def clean_by_world(sales, listings, odd_ratio, outlier_ratio, ref=None):
    """서버마다 따로 이상 거래·미끼 매물을 가른다. (남긴 판매, 뺀 판매, 남긴 매물, 미끼 매물)

    톤베리가 원래 1,000길대면 1,000길은 정상이다. 그 서버 중앙값이랑만 비교한다.
    """
    kept, dropped, good, bait = [], [], [], []
    # 서버 하나에 판매가 몇 건 없거나 이상한 거래만 몰려 있으면 그 서버 중앙값으론 못 거른다.
    # 그래서 한국 전체 판매가(가운데 값)보다 DC_ODD_RATIO 배 넘게 비싼 건 먼저 뺀다 (예: 50길짜리 은반지가 수천만 길)
    if ref is None and len(sales) >= 3:
        ref = statistics.median_low(s[0] for s in sales)
    if odd_ratio and ref:
        crazy = [s for s in sales if s[0] > ref * DC_ODD_RATIO]
        if crazy:
            dropped += crazy
            sales = [s for s in sales if s[0] <= ref * DC_ODD_RATIO]
    for w in {s[4] for s in sales} | {l[3] for l in listings}:
        k, d = split_odd_sales([s for s in sales if s[4] == w], odd_ratio)
        kept += k
        dropped += d
        mid = statistics.median(s[0] for s in k) if k else None
        for l in listings:
            if l[3] == w:
                (bait if mid and outlier_ratio and l[0] < mid * outlier_ratio else good).append(l)
    return kept, dropped, good, bait


def cleaned(entry, hq, hours, outlier_ratio=0.0, odd_ratio=0.0):
    """기간·품질로 거른 뒤 서버별로 이상 거래·미끼를 가른 결과 (남긴 판매, 뺀 판매, 남긴 매물, 미끼 매물)."""
    since = entry.get("fetched_at", time.time()) - hours * 3600
    sales = [s for s in entry["sales"] if s[3] >= since and (hq is None or s[2] == hq)]
    listings = [l for l in entry["listings"] if hq is None or l[2] == hq]
    return clean_by_world(sales, listings, odd_ratio, outlier_ratio, item_reference(entry))


def item_reference(entry):
    """그 템의 '보통 값' (이상 거래 거르는 기준).
    판매가 가운데(낮은 쪽) 값과 지금 매물 가운데 값 중 낮은 쪽. 품질·서버·기간 상관없이 받아 둔 것 전부로 본다.
    길 옮기기용 거래(50길짜리 은반지를 3,000만 길에 4번)가 판매 기록 절반을 넘으면 판매가만으론 못 거르는데,
    그런 템도 장터 매물은 보통 값이라 매물 가운데 값이 잡아 준다."""
    sales = [s[0] for s in entry["sales"]]
    listings = [l[0] for l in entry["listings"]]
    refs = [statistics.median_low(x) for x in (sales, listings) if len(x) >= 3]
    return min(refs) if refs else None


def market_stats(entry, hq, hours, outlier_ratio=0.0, world=None, odd_ratio=0.0, clean=None):
    """hq=None 이면 품질 구분 없이, True/False 면 그 품질만. world=None 이면 데이터센터 전체, 월드ID 면 그 서버만.

    이상 거래(odd_ratio)와 미끼 매물(outlier_ratio)은 서버마다 그 서버 중앙값 기준으로 거른다.
    clean 에 cleaned() 결과를 주면 다시 안 가른다 (서버 보기마다 같은 걸 반복하지 않게).
    """
    st = Stats()
    if not entry:
        return st
    listings = [l for l in entry["listings"] if hq is None or l[2] == hq]
    kept, dropped, good, bait = clean or cleaned(entry, hq, hours, outlier_ratio, odd_ratio)
    mine = lambda w: world is None or w == world
    sales = [s for s in kept if mine(s[4])]
    st.dropped = [s for s in dropped if mine(s[4])]
    st.good_listings = sorted((l for l in good if mine(l[3])), key=lambda l: l[0])
    st.bait = [l for l in bait if mine(l[3])]
    st.sale_count = len(sales)
    st.sold_qty = sum(s[1] for s in sales)
    if sales:
        st.median = statistics.median(s[0] for s in sales)
        if entry.get("fetched_at"):
            st.quiet_days = max(0.0, (entry["fetched_at"] - max(s[3] for s in sales)) / 86400)
    counts = entry.get("counts")
    if counts is None:  # 예전 캐시 형식
        st.listing_count = len(listings)
    else:  # 저장은 싼 매물만 했으니 개수는 따로 센 값으로
        st.listing_count = sum(n for key, n in counts.items()
                               if (world is None or key.split(":")[0] == str(world))
                               and (hq is None or key.split(":")[1] == str(int(hq))))
    if st.good_listings:
        st.min_listing = st.good_listings[0][0]
    st.last_upload = (entry.get("last_upload") or 0) / 1000
    return st


@dataclass
class CostNode:
    item_id: int
    need: int  # 총 필요 수량
    unit_cost: float = None  # 개당 비용 (None = 가격 모름)
    source: str = "시세 없음"  # 거래소 / NPC / 직접 제작 / 직접 채집 / 시세 없음
    note: str = ""
    recipe: object = None
    children: list = field(default_factory=list)  # [(CostNode, 1회 제작당 수량)]
    alt: object = None  # 안 고른 다른 방법 (직접 제작 ↔ 거래소·NPC) — 화면에서 바꿔 볼 수 있게


class Calculator:
    def __init__(self, gd, market, cfg, seller_tax, sell_hq=False, batch_size=1, job_levels=None,
                 buy_world=None, world_names=None, home_world=None):
        self.gd = gd
        self.job_levels = job_levels or cfg["job_levels"]
        # 재료 구매 범위: None = 데이터센터 전체, 월드ID = 그 서버만
        self.buy_world = buy_world
        self.world_names = world_names or {}
        self.home_world = home_world
        # 순위 '보기': 통합(dc) + 서버별. 판매 쪽은 전부 이 보기마다 따로 계산한다
        self.views = [("dc", None)] + [(str(w), int(w)) for w in self.world_names]
        self.market = market
        self.cfg = cfg
        self.seller_tax = seller_tax
        self.buyer_tax = cfg["buyer_tax_rate"]
        self.hours = cfg["history_hours"]
        self.outlier_ratio = cfg["outlier_ratio"]
        self.sell_hq = sell_hq  # False = NQ 시세, True = HQ 시세, None = NQ·HQ 통합 시세
        self.batch = max(1, int(batch_size))
        # 중간재료는 직접 만드는 게 사는 것보다 이만큼(비율) 이상 싸야 만든다 (시간·수고·시세 오차 몫)
        self.craft_margin = float(cfg.get("craft_margin", 0.1))
        self.self_gathered = gd.ids_by_name(cfg.get("self_gathered_items"))
        self.npc_ignore = gd.ids_by_name(cfg.get("npc_ignore_items"))
        self._memo = {}
        self.free = {}  # {아이템ID: 비고} — 교환으로 얻는 재료라 길은 안 드는 것 (⚒️ 교환 재료로 만들기)
        self._stats = {}
        self._clean = {}
        self._floor = {}
        self.odd_ratio = cfg.get("odd_sale_ratio", 3)
        self.furniture = set(cfg["furniture_ui_categories"])
        # ItemUICategory → (분류, 세부 분류)
        self.groups = {}
        for group, value in (cfg.get("item_groups") or {}).items():
            for sub, cats in (value.items() if isinstance(value, dict) else [("", value)]):
                for c in cats:
                    self.groups[c] = (group, sub)

    def stats(self, item_id, hq=None, outlier_ratio=0.0, world=None):
        """market_stats 결과를 기억해 둔다 (같은 재료를 여러 레시피가 쓰니까)."""
        key = (item_id, hq, outlier_ratio, world)
        if key not in self._stats:
            entry = self.market.get(item_id)
            self._stats[key] = market_stats(entry, hq, self.hours, outlier_ratio, world, self.odd_ratio,
                                            self.cleaned(item_id, hq, outlier_ratio) if entry else None)
        return self._stats[key]

    def cleaned(self, item_id, hq=None, outlier_ratio=0.0):
        """서버별 이상 거래·미끼 가르기는 아이템·품질마다 한 번만 한다."""
        key = (item_id, hq, outlier_ratio)
        if key not in self._clean:
            kept, dropped, good, bait = cleaned(self.market.get(item_id), hq, self.hours, outlier_ratio, self.odd_ratio)
            # 길 옮기기 거래: 100만 길 넘는 딱 떨어지는 값인데 만드는 원가(또는 NPC 값)의 수천 배면 판매 기록이 그것뿐이어도 뺀다
            floor = self.cost_floor(item_id)
            if floor and self.odd_ratio:
                fake = [x for x in kept if x[0] >= 1_000_000 and x[0] % 100_000 == 0 and x[0] > floor * GIL_MOVE_RATIO]
                if fake:
                    kept = [x for x in kept if x not in fake]
                    dropped = dropped + fake
            self._clean[key] = kept, dropped, good, bait
        return self._clean[key]

    def cost_floor(self, item_id):
        """이 템을 구하는 데 드는 대충 최소 비용 (NPC 값 또는 직접 만드는 원가). 모르면 None."""
        if item_id in self._floor:
            return self._floor[item_id]
        self._floor[item_id] = None  # 재귀 막기
        costs = [self.gd.npc_prices[item_id]] if item_id in self.gd.npc_prices else []
        for r in self.gd.recipes_by_result.get(item_id, []):
            node = self.craft(r, 1, (item_id,))
            if node.unit_cost:
                costs.append(node.unit_cost)
        self._floor[item_id] = min(costs) if costs else None
        return self._floor[item_id]

    # ── 재료 구매 ──
    def market_buy_price(self, item_id, need):
        """거래소에서 need 개를 살 때의 평균 단가 (세금 제외). 비고에는 사러 갈 서버를 적는다."""
        entry = self.market.get(item_id)
        if not entry:
            return None, ""
        listings = sorted((l[0], l[1], l[3]) for l in entry["listings"]
                          if self.buy_world is None or l[3] == self.buy_world)
        bought, spent, worlds = 0, 0, []
        for price, qty, world in listings:
            take = min(qty, need - bought)
            bought += take
            spent += take * price
            name = self.world_names.get(str(world), str(world))
            if name not in worlds:
                worlds.append(name)
            if bought >= need:
                return spent / bought, ", ".join(worlds)
        median = self.stats(item_id, world=self.buy_world).median
        where = ", ".join(worlds)
        if bought and median:
            return max(spent / bought, median), f"{where} (매물 부족)"
        if bought:
            return spent / bought, f"{where} (매물 부족)"
        if median:
            return median, "매물 없음(최근 판매가)"
        return None, ""

    def best(self, item_id, need, stack=()):
        """재료 하나를 구하는 가장 싼 방법."""
        key = (item_id, need)
        if key in self._memo:
            return self._memo[key]
        if item_id in self.free:
            node = CostNode(item_id, need, 0, "교환", self.free[item_id])
            self._memo[key] = node
            return node
        if item_id in self.self_gathered:
            node = CostNode(item_id, need, 0, "직접 채집")
            self._memo[key] = node
            return node

        options = []
        if item_id in self.gd.npc_prices and item_id not in self.npc_ignore:
            options.append(CostNode(item_id, need, self.gd.npc_prices[item_id], "NPC"))
        price, note = self.market_buy_price(item_id, need)
        if price is not None:
            options.append(CostNode(item_id, need, price * (1 + self.buyer_tax), "거래소", note))
        star_crafts = []  # ★ 레시피: 추천은 안 하지만 화면에서 '직접 만들기' 로 고를 수는 있게 (장비·비전서가 있는 사람용)
        if item_id not in stack:
            for r in self.gd.recipes_by_result.get(item_id, []):
                star = not can_craft_intermediate(r, self.cfg, self.job_levels)
                if star and not (r.stars and can_craft_intermediate(r, self.cfg, self.job_levels, allow_stars=True)):
                    continue
                crafted = self.craft(r, math.ceil(need / r.result_amount), stack + (item_id,))
                if crafted.unit_cost is not None:
                    (star_crafts if star else options).append(crafted)

        buys = [n for n in options if n.source != "직접 제작"]
        crafts = [n for n in options if n.source == "직접 제작"]
        buy = min(buys, key=lambda n: n.unit_cost) if buys else None
        made = min(crafts, key=lambda n: n.unit_cost) if crafts else None
        if buy and made:
            node, other = (made, buy) if made.unit_cost < buy.unit_cost * (1 - self.craft_margin) else (buy, made)
            node = CostNode(**{**node.__dict__, "alt": other})  # 메모끼리 alt 가 엉키지 않게 새로
        else:
            node = buy or made or CostNode(item_id, need)
        if star_crafts and node.alt is None and node.source != "직접 제작" and node.unit_cost is not None:
            node = CostNode(**{**node.__dict__, "alt": min(star_crafts, key=lambda n: n.unit_cost)})
        self._memo[key] = node
        return node

    def craft(self, recipe, crafts, stack=()):
        """recipe 를 crafts 번 만들 때의 개당 원가."""
        node = CostNode(recipe.result_id, crafts * recipe.result_amount, source="직접 제작", recipe=recipe)
        total = 0
        for iid, amt in recipe.ingredients:
            child = self.best(iid, amt * crafts, stack + (recipe.result_id,))
            node.children.append((child, amt))
            if child.unit_cost is None:
                total = None
            elif total is not None:
                total += child.unit_cost * amt
        node.unit_cost = None if total is None else total / recipe.result_amount
        return node

    # ── 완성품 한 줄 평가 ──
    def evaluate(self, recipe):
        item = self.gd.items[recipe.result_id]
        hq = self.sell_hq if item.can_hq else None
        tree = self.craft(recipe, self.batch, ())

        extra = []  # 보기와 상관없는 뱃지
        tips = {}   # 뱃지 글자 → 마우스 올리믄 나오는 설명
        if recipe.secret_book:
            extra.append(f"비전서: {recipe.secret_book}")
        if recipe.quest_unlock:
            extra.append("퀘스트 해금")
            tips["퀘스트 해금"] = "퀘스트를 깨야 배울 수 있는 레시피다 개굴."
        # 판매 품질은 기타 칸 대신 이름 끝 HQ 마크로 보여준다 (화면 쪽)

        dc = self.stats(recipe.result_id, hq, self.outlier_ratio, None)
        row = {
            "recipe_id": recipe.id,
            "아이템명": self.gd.display_name(recipe),
            "직업": recipe.job_name,
            "레시피 레벨": recipe.job_level,
            "원가": tree.unit_cost,
            "업데이트": dc.last_upload or None,
            "기타": extra,
            "뱃지 설명": tips,
            "분류": "가구" if item.ui_category in self.furniture else self.groups.get(item.ui_category, ("기타", ""))[0],
            "세부": "" if item.ui_category in self.furniture else self.groups.get(item.ui_category, ("기타", ""))[1],
            "재료 여유 배수": self.material_ratio(tree),
            "결과물 개수": recipe.result_amount,
            "판매 품질": hq,
            "제외 사유": "",
            "보기": {key: self.view(recipe.result_id, item, hq, world, tree.unit_cost) for key, world in self.views},
            "근거": self.evidence(recipe.result_id, hq),
        }
        if tree.unit_cost is None:
            missing = sorted({self.gd.name(n.item_id) for n in walk(tree) if n.unit_cost is None and not n.children})
            row["제외 사유"] = "재료 시세가 없다 개굴: " + ", ".join(missing)
        elif dc.median is None:
            row["제외 사유"] = f"{self.hours // 24:.0f}일 동안 판매 기록이 없다 개굴"
            if hq is not None:
                other = self.stats(recipe.result_id, not hq, self.outlier_ratio).sale_count
                q, o = ("HQ", "NQ") if hq else ("NQ", "HQ")
                row["제외 사유"] = (f"{q} 로 팔린 기록이 없다 개굴 — {o} 로는 {other}건 팔렸으니 사이드바 판매 품질을 {o} 나 통합으로 바꿔 봐라 개굴"
                                 if other else f"{self.hours // 24:.0f}일 동안 판매 기록이 없다 개굴 (NQ·HQ 둘 다)")
        self.world_badge(row)
        return row, tree

    def evaluate_gather(self, g):
        """채집템 한 줄. 재료비가 없으니 판매가 × (1 − 판매세) 가 그대로 순수익이다."""
        item = self.gd.items[g.item_id]
        hq = self.sell_hq if item.can_hq else None
        extra, tips = [], {}
        if g.timed:
            extra.append("⏰ 시간 한정")
            tips["⏰ 시간 한정"] = "정해진 에오르제아 시간에만 열리는 채집지(미지·전설 등)에서 나온다 개굴. 아무 때나 못 캔다 개굴."
        dc = self.stats(g.item_id, hq, self.outlier_ratio, None)
        crystal = item.ui_category == CRYSTAL_UI_CATEGORY
        row = {
            "item_id": g.item_id,
            "아이템명": "★" * g.stars + item.name,
            "직업": g.job,
            "레벨": g.level,
            "업데이트": dc.last_upload or None,
            "기타": extra,
            "뱃지 설명": tips,
            "분류": "크리스탈" if crystal else ("시간 한정" if g.timed else "일반"),
            "판매 품질": hq,
            "제외 사유": "" if dc.median is not None else f"{self.hours // 24:.0f}일 동안 판매 기록이 없다 개굴",
            "보기": {key: self.view(g.item_id, item, hq, world, 0) for key, world in self.views},
            "근거": self.evidence(g.item_id, hq),
        }
        self.world_badge(row)
        return row

    def view(self, item_id, item, hq, world, unit_cost):
        """한 '보기'(통합 또는 서버 하나)에서의 판매가·순수익·판매 지표·뱃지."""
        st = self.stats(item_id, hq, self.outlier_ratio, world)
        v = {"sales": st.sale_count, "soldQty": st.sold_qty, "listings": st.listing_count,
             "median": st.median, "minListing": st.min_listing, "sell": None, "net": None, "margin": None,
             "daily": None, "sellDays": None, "badges": [], "tips": {}, "cap": None, "dropped": len(st.dropped),
             "trend": self.trend(item_id, hq, world), "quality": None}
        if st.median is None or unit_cost is None:
            return v
        badges, tips = v["badges"], v["tips"]
        sell, cap = self.sale_price(item_id, hq, st, world)
        net = sell * (1 - self.seller_tax) - unit_cost
        v.update(sell=sell, net=net, cap=cap, margin=net / unit_cost * 100 if unit_cost > 0 else None,
                 daily=net * st.sold_qty / (self.hours / 24))
        if cap is not None:
            text = "🔻 HQ 시세로 깎음"
            badges.append(text)
            tips[text] = (f"HQ 가 보통 {cap:,.0f}길에 팔리는데 NQ 를 그보다 비싸게는 못 판다 개굴. 그래서 {cap:,.0f}길로 잡았다 개굴."
                          if world is None else
                          f"이 서버에 HQ 가 {cap:,.0f}길에 올라와 있어서 NQ 를 그보다 비싸게는 못 판다 개굴. 그래서 {cap:,.0f}길로 잡았다 개굴.")
        if st.dropped:
            text = "❗ 이상 거래 포착"
            badges.append(text)
            shown = ", ".join(f"{self.world_name(x[4])} {x[0]:,}길×{x[1]}" for x in sorted(st.dropped, key=lambda x: -x[0])[:3])
            tips[text] = (f"{self.hours // 24:.0f}일 판매 {st.sale_count + len(st.dropped)}건 중 {len(st.dropped)}건이 "
                          f"그 서버 보통 가격(중앙값)이랑 {self.odd_ratio:g}배 넘게 차이 나서 뺐다 개굴 ({shown}). "
                          "실수로 잘못 판 거나 짜고 치는 거래일 수 있어서 판매가·판매량 계산에 안 넣었다 개굴.")
        if st.sale_count < 5 and st.listing_count == 0:
            text = "⚠ 근거 약함"
            badges.append(text)
            tips[text] = (f"{self.hours // 24:.0f}일 동안 {st.sale_count}건 팔린 게 전부고 지금 매물도 없어서, "
                          "몇 건 안 되는 기록으로 판매가를 잡았다 개굴. 게임에서 한번 확인해 봐라 개굴.")
        v["sellDays"], cheapest = self.sell_outlook(sell, st)
        if len(cheapest) >= 2 and cheapest[0] > 0 and st.listing_count >= 5:
            gap = (cheapest[1] - cheapest[0]) / cheapest[0]
            if gap < 0.02:
                text = "🔥 덤핑 경쟁"
                badges.append(text)
                tips[text] = (f"제일 싼 매물 {cheapest[0]:,}길, 2번째 {cheapest[1]:,}길 — 차이가 {gap * 100:.1f}%밖에 안 난다 개굴. "
                              "서로 1길씩 깎아 파는 중이라 올리면 금방 밑으로 밀린다 개굴.")
        if item.stack_size > 1:
            v["bundles"] = self.bundles(item_id, hq, world, item.stack_size)
            best = v["bundles"]["best"]
            if best is not None and v["bundles"]["sales"] >= 3:
                band = v["bundles"]["bands"][best]
                text = f"📦 {band['label']}씩"
                badges.append(text)
                tips[text] = (f"{band['label']} 묶음이 제일 자주 팔렸다 개굴 ({v['bundles']['sales']}건 중 {band['sales']}건). "
                              "많이 묶어 올리면 잘 안 사 가니까 이 정도로 나눠 올려라 개굴.")
                if world is None and self.home_world:  # 통합 보기: 서버마다 경향이 달라서 내 서버 것도 같이 알려준다
                    hb = self.bundles(item_id, hq, int(self.home_world), item.stack_size)
                    if hb["best"] is not None and hb["best"] != best:
                        h = hb["bands"][hb["best"]]
                        tips[text] += (f" 단, {self.world_name(self.home_world)}에서는 {h['label']} 묶음이 제일 많이 팔렸다 개굴"
                                       f" ({hb['sales']}건 중 {h['sales']}건). 서버마다 다르니까 재료 상세의 서버별 묶음도 봐라 개굴.")
        change = v["trend"]["change"]
        if change is not None and change <= -10:
            text = f"📉 하락 중 {change:.0f}%"
            badges.append(text)
            tips[text] = f"최근 2일 판매가 중앙값이 그 전 며칠보다 {-change:.0f}% 떨어졌다 개굴. 만들어 놓고 보면 값이 더 빠질 수 있다 개굴."
        if item.can_hq:
            v["quality"] = self.quality_compare(item_id, unit_cost, world)
        if item.can_hq and hq is not None:
            other_name = "NQ" if hq else "HQ"
            other = v["quality"][other_name]
            if other["net"] is not None and other["net"] > net * 1.1 and other["net"] - net >= 1000:
                text = f"✨ {other_name}면 +{other['net'] - net:,.0f}"
                badges.append(text)
                tips[text] = (f"{other_name} 로 팔면 개당 {other['net']:,.0f}길 남는다 개굴 (지금 기준 {net:,.0f}길). "
                              f"대신 {other_name} 로 만들 수 있어야 한다 개굴.")
        return v

    def bundles(self, item_id, hq, world, stack):
        """묶음 크기별로 판매 건수·팔린 수량·개당 중앙값·지금 매물 수. best = 제일 자주 팔린 묶음 칸."""
        edges = [e for e in BUNDLE_EDGES if e < stack] + [stack]
        bands, lo = [], 1
        for hi in edges:
            bands.append({"label": f"{lo}개" if lo == hi else f"{lo}~{hi}개", "lo": lo, "hi": hi,
                          "sales": 0, "units": 0, "prices": [], "listed": 0})
            lo = hi + 1
        band_of = lambda q: next((b for b in bands if q <= b["hi"]), bands[-1])
        kept = [s for s in self.cleaned(item_id, hq, self.outlier_ratio)[0] if world is None or s[4] == world]
        for s in kept:
            b = band_of(s[1])
            b["sales"] += 1
            b["units"] += s[1]
            b["prices"].append(s[0])
        st = self.stats(item_id, hq, self.outlier_ratio, world)
        for l in st.good_listings:
            band_of(l[1])["listed"] += 1
        for b in bands:
            prices = b.pop("prices")
            b["unit"] = statistics.median(prices) if prices else None
        best = max(range(len(bands)), key=lambda i: (bands[i]["sales"], bands[i]["units"])) if kept else None
        listed = max(range(len(bands)), key=lambda i: bands[i]["listed"]) if st.good_listings else None
        return {"bands": bands, "best": best, "listedMost": listed, "sales": len(kept), "stack": stack}

    def world_badge(self, row):
        """통합 보기에서: 내 서버보다 확실히 더 남는 서버가 있으믄 🌐 뱃지."""
        worlds = [(key, v) for key, v in row["보기"].items() if key != "dc"]
        ranked = [(key, v) for key, v in worlds if v["net"] is not None and v["sales"] >= 2]
        if not ranked:
            return
        best_key, best = max(ranked, key=lambda kv: kv[1]["net"])
        home = row["보기"].get(str(self.home_world))
        if best_key == str(self.home_world) or not home or home["net"] is None or best["net"] <= 0:
            return
        diff = best["net"] - home["net"]
        if diff >= 1000 and diff >= abs(home["net"]) * 0.1:
            name, home_name = self.world_name(best_key), self.world_name(self.home_world)
            text = f"🌐 {name} +{diff:,.0f}"
            dc = row["보기"]["dc"]
            dc["badges"].append(text)
            dc["tips"][text] = (f"{name} 서버에서 팔면 개당 {best['net']:,.0f}길, {eun(home_name)} {home['net']:,.0f}길 남는다 개굴. "
                                "거기 리테이너 있는 캐릭터가 있어야 올릴 수 있다 개굴. 위에서 서버를 고르면 서버별 순위도 볼 수 있다 개굴.")

    def world_name(self, wid):
        return self.world_names.get(str(wid), str(wid))

    def sale_price(self, item_id, hq, st, world):
        """(판매 예상가, HQ 시세 때문에 깎은 값 또는 None).

        서버별: min(중앙값, 최저 매물), NQ 로 팔 때는 그 서버 HQ 최저 매물보다 비싸게 몬 판다.
        통합:   중앙값, NQ 로 팔 때는 HQ 중앙값보다 비싸게 몬 판다.
        """
        if world is None:
            sell = st.median
            if hq is False:
                hq_med = self.stats(item_id, True, self.outlier_ratio, None).median
                if hq_med is not None and hq_med < sell:
                    return hq_med, hq_med
            return sell, None
        sell = min(st.median, st.min_listing) if st.min_listing else st.median
        if hq is False:
            hq_min = self.stats(item_id, True, self.outlier_ratio, world).min_listing
            if hq_min is not None and hq_min < sell:
                return hq_min, hq_min
        return sell, None

    def evidence(self, item_id, hq):
        """판매가 근거를 서버별로: 서버마다 중앙값·최저 매물, 최근 판매, 싼 매물 (이상 거래·미끼 표시)."""
        entry = self.market.get(item_id) or {"sales": [], "listings": [], "fetched_at": time.time()}
        since = entry.get("fetched_at", time.time()) - self.hours * 3600
        out = []
        for wid in self.world_names:
            wid = int(wid)
            st = self.stats(item_id, hq, self.outlier_ratio, wid)
            sales = sorted((x for x in entry["sales"] if x[3] >= since and x[4] == wid and (hq is None or x[2] == hq)),
                           key=lambda x: -x[3])
            out.append({
                "world": self.world_name(wid), "home": wid == self.home_world, "median": st.median,
                "sales": st.sale_count, "dropped": len(st.dropped), "minListing": st.min_listing,
                "listings": st.listing_count,
                "recent": [{"when": datetime.fromtimestamp(x[3], KST).strftime("%m/%d %H:%M"), "hq": x[2],
                            "price": x[0], "qty": x[1], "odd": x in st.dropped} for x in sales[:5]],
                "cheap": [{"hq": l[2], "price": l[0], "qty": l[1], "bait": l in st.bait}
                          for l in sorted(st.good_listings + st.bait, key=lambda l: l[0])[:3]],
            })
        out.sort(key=lambda w: (not w["home"], w["median"] is None, -(w["median"] or 0)))
        return {"quality": "전체" if hq is None else ("HQ" if hq else "NQ"), "worlds": out}

    def sell_outlook(self, sell, st):
        """(예상 판매 소요일, 싼 매물 가격 앞의 2개).

        내 가격 이하로 올라온 매물 수량 + 내 1개를, 하루 평균 판매 수량으로 나눈다.
        단, 기간 앞쪽에만 몰려 팔리고 그 뒤로 며칠째 안 팔렸으면 적어도 그만큼은 걸린다고 본다
        (예: 14일 중 첫날에만 팔리고 12일째 조용하면 5일이 아니라 12일).
        """
        ahead = sum(l[1] for l in st.good_listings if l[0] <= sell)
        daily = st.sold_qty / (self.hours / 24)
        days = (ahead + 1) / daily if daily > 0 else None
        if days is not None and st.quiet_days is not None:
            days = max(days, st.quiet_days)
        return days, [l[0] for l in st.good_listings[:2]]

    def quality_compare(self, item_id, unit_cost, world):
        """NQ 로 팔 때와 HQ 로 팔 때 비교 (재료비는 같다고 보고)."""
        out = {}
        for name, hq in (("NQ", False), ("HQ", True)):
            st = self.stats(item_id, hq, self.outlier_ratio, world)
            sell = self.sale_price(item_id, hq, st, world)[0] if st.median is not None else None
            out[name] = {
                "sell": sell,
                "net": sell * (1 - self.seller_tax) - unit_cost if sell is not None else None,
                "sales": st.sale_count,
                "listings": st.listing_count,
            }
        return out

    def trend(self, item_id, hq, world):
        """기간 내 하루 단위 판매가 중앙값·판매 수량, 그리고 최근 2일 vs 그 전 가격 변화(%). 이상 거래는 뺀다."""
        entry = self.market.get(item_id)
        n_days = max(1, int(self.hours // 24))
        if not entry:
            return {"days": [], "change": None}
        end = entry.get("fetched_at", time.time())
        start = end - n_days * 86400
        kept = [s for s in self.cleaned(item_id, hq, self.outlier_ratio)[0]
                if s[3] >= start and (world is None or s[4] == world)]
        buckets = [[] for _ in range(n_days)]
        for s in kept:
            buckets[min(n_days - 1, int((s[3] - start) // 86400))].append(s)
        days = []
        for i, b in enumerate(buckets):
            label = datetime.fromtimestamp(start + (i + 1) * 86400 - 1, KST).strftime("%m/%d")
            days.append({"date": label, "median": statistics.median(x[0] for x in b) if b else None,
                         "units": sum(x[1] for x in b), "count": len(b)})
        recent = [x[0] for b in buckets[-2:] for x in b]
        before = [x[0] for b in buckets[:-2] for x in b]
        change = None
        if len(recent) >= 2 and len(before) >= 2:
            change = (statistics.median(recent) / statistics.median(before) - 1) * 100
        return {"days": days, "change": change}

    def material_ratio(self, tree):
        """거래소에서 사는 재료들 중 (기간 내 판매 수량 ÷ 필요 수량) 의 최솟값. 거래소 재료가 없으면 무한대."""
        ratio = math.inf
        for node in walk(tree):
            if node.source == "거래소":
                sold = self.stats(node.item_id, world=self.buy_world).sold_qty
                ratio = min(ratio, sold / node.need)
        return ratio


def eun(word):
    """받침 있으믄 '은', 없으믄 '는'."""
    last = word[-1] if word else ""
    return word + ("은" if "가" <= last <= "힣" and (ord(last) - 0xAC00) % 28 else "는")


def walk(node):
    yield node
    for child, _ in node.children:
        yield from walk(child)


def shopping_list(tree):
    """1회 제작에 실제로 사야 하는 것들 (직접 제작하는 중간재료는 그 재료로 풀어서)."""
    out = {}

    def go(node, qty):
        if node.source == "직접 제작" and node.children:
            for child, amt in node.children:
                go(child, qty * amt / node.recipe.result_amount)
            return
        world = ""
        if node.source == "거래소":
            world = node.note.split(" (")[0] if node.note and not node.note.startswith("매물 없음") else "서버 미정"
        key = (node.item_id, node.source, world)
        if key not in out:
            out[key] = {"id": node.item_id, "qty": 0.0, "unit": node.unit_cost, "source": node.source, "world": world}
        out[key]["qty"] += qty

    for child, amt in tree.children:
        go(child, amt)
    return list(out.values())


def detail_rows(calc, tree):
    """재료 상세 표 (중간재료는 들여쓰기로 하위 재료 표시)."""
    rows = []

    def add(node, amt, depth):
        st = calc.stats(node.item_id, world=calc.buy_world)
        rows.append({
            "depth": depth,
            "id": node.item_id,
            "name": calc.gd.name(node.item_id),
            "재료": "　" * depth + ("└ " if depth else "") + calc.gd.name(node.item_id),
            "1회 제작당 수량": amt,
            "총 필요 수량": node.need,
            "단가": node.unit_cost,
            "소계(1회 제작)": node.unit_cost * amt if node.unit_cost is not None else None,
            "구매처": node.source,
            "판매 수량(기간)": st.sold_qty,
            "현재 매물 수": st.listing_count,
            "비고(구매 서버)": node.note,
        })
        for child, child_amt in node.children:
            add(child, child_amt, depth + 1)

    for child, amt in tree.children:
        add(child, amt, 0)
    return rows


def seller_tax_rate(cfg, tax_rates, city=None):
    city = city or cfg["tax_city"]
    if not tax_rates:
        return cfg["default_tax_rate"], "기본값"
    if city == "min":
        best = min(tax_rates, key=tax_rates.get)
        return tax_rates[best], best
    if city in tax_rates:
        return tax_rates[city], city
    return cfg["default_tax_rate"], "기본값"


def analyze(gd, market, cfg, targets, seller_tax, **options):
    """대상 레시피 전체를 평가해서 (rows, {recipe_id: (recipe, tree)}, calc) 를 돌려준다.

    options 는 Calculator 인자 (sell_hq, batch_size, job_levels, buy_world, world_names, home_world).
    """
    calc = Calculator(gd, market, cfg, seller_tax, **options)
    trees = {}
    rows = []
    for r in targets:
        row, tree = calc.evaluate(r)
        rows.append(row)
        trees[r.id] = (r, tree)
    return rows, trees, calc


def analyze_gather(gd, market, cfg, gathers, seller_tax, **options):
    """채집템 전체를 평가해서 (rows, calc) 를 돌려준다."""
    calc = Calculator(gd, market, cfg, seller_tax, **options)
    return [calc.evaluate_gather(g) for g in gathers], calc


if __name__ == "__main__":
    from .config import load_config
    from .gamedata import GameData, target_recipes
    from .market import MarketCache, Universalis, resolve_server

    cfg = load_config()
    gd = GameData()
    api = Universalis(cfg["universalis_base_url"], cfg["request_interval_sec"])
    server = resolve_server(api, cfg)
    cache = MarketCache(server)
    tax, city = seller_tax_rate(cfg, cache.tax_rates)
    targets = list(target_recipes(gd, cfg, True, cfg["recipe_level_min"], cfg["recipe_level_max"]))
    rows, trees, calc = analyze(
        gd, cache.items, cfg, targets, tax, sell_hq={"NQ": False, "HQ": True}.get(cfg.get("sell_quality", "NQ")), batch_size=cfg["batch_size"],
        buy_world=None if cfg["buy_scope"] == "dc" else server["world_id"],
        world_names=server["world_names"], home_world=server["world_id"],
    )
    dc = lambda r: r["보기"]["dc"]
    ok = sorted((r for r in rows if dc(r)["net"] is not None), key=lambda r: -dc(r)["net"])
    buy = f"{server['dc']} 전체" if cfg["buy_scope"] == "dc" else server["world"]
    print(f"판매 시세: {server['dc']} 통합 / 재료 구매: {buy} / 판매세 {tax:.0%} ({city})")
    print(f"레벨 {cfg['recipe_level_min']}~{cfg['recipe_level_max']} 계산된 레시피 {len(ok)}/{len(rows)}개 (필터 적용 전)\n")
    for i, r in enumerate(ok[:15], 1):
        v = dc(r)
        print(f"{i:>2}. [{r['직업']}] {r['아이템명']:<20} 판매 {v['sell']:>9,.0f}  원가 {r['원가']:>9,.0f}  "
              f"순수익 {v['net']:>9,.0f}  수익률 {v['margin'] or 0:>6.1f}%  판매 {v['sales']}건  매물 {v['listings']}")
    for r in ok[:3]:
        print(f"\n── {r['아이템명']} 원가 내역 ──")
        for d in detail_rows(calc, trees[r["recipe_id"]][1]):
            unit = f"{d['단가']:,.0f}" if d["단가"] is not None else "-"
            print(f"  {d['재료']:<16} x{d['1회 제작당 수량']:<3} 단가 {unit:>8}  {d['구매처']} {d['비고(구매 서버)']}")
