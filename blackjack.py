import io
import time
import random
import sqlite3
import asyncio
import discord
from discord.ext import commands, tasks
from discord import app_commands

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False
    print("⚠️ Chưa cài thư viện Pillow! Chạy 'pip install Pillow' để hiển thị hình ảnh lá bài thật.", flush=True)

# ==========================================
# CẤU HÌNH HỆ THỐNG BLACKJACK (CHUẨN OWO)
# ==========================================
DB_FILE = "blackjack_economy.db"
CHANNEL_NHA_TU = 1552432404730486864     # Dùng chung guild để tìm kênh database-nhatu
MONEY_ADMIN_IDS = [489462098896617513]     # Danh sách ID có quyền cộng tiền
MAX_BET = 250_000                        # Giới hạn cược tối đa mỗi ván
DAILY_REWARD = 1_000                     # Thưởng điểm danh mỗi ngày
START_BALANCE = 2_000                    # Vốn khởi nghiệp cho người chơi mới
MAX_PVP_PLAYERS = 5                      # Hỗ trợ tối đa 5 người (1v1 đến 1v1v1v1v1)
GAME_TIMEOUT_SEC = 600.0                 # Thời gian chờ tối đa 600s cho sảnh và lượt đánh

SUITS = ["S", "H", "D", "C"]               # Spades, Hearts, Diamonds, Clubs
RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]

conn = None
cursor = None
DB_CHANNEL_ID = None
DB_LOADED = False
DB_DIRTY = False

active_bj_games = set()
user_active_views = {}


def is_money_admin(user_id: int) -> bool:
    return user_id in MONEY_ADMIN_IDS


# ==========================================
# QUẢN LÝ DATABASE & BACKUP DISCORD CLOUD
# ==========================================
async def get_db_channel(bot):
    global DB_CHANNEL_ID
    if DB_CHANNEL_ID:
        ch = bot.get_channel(DB_CHANNEL_ID)
        if ch:
            return ch

    ref_channel = bot.get_channel(CHANNEL_NHA_TU)
    if not ref_channel:
        return None
    guild = ref_channel.guild

    for channel in guild.text_channels:
        if channel.name == "database-nhatu":
            DB_CHANNEL_ID = channel.id
            return channel
    return None


async def init_sqlite(bot):
    global conn, cursor, DB_LOADED
    if DB_LOADED:
        return

    db_channel = await get_db_channel(bot)
    if db_channel:
        try:
            async for msg in db_channel.history(limit=25):
                if msg.author == bot.user and "🎰 [DATABASE_BLACKJACK]" in msg.content and msg.attachments:
                    att = msg.attachments[0]
                    if att.filename == DB_FILE:
                        await att.save(DB_FILE)
                        print("✅ Đã khôi phục SQLite Blackjack Economy từ Discord Cloud!", flush=True)
                        break
        except Exception as e:
            print(f"[BJ_DB] Lỗi tải DB từ Discord: {e}", flush=True)

    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            balance INTEGER DEFAULT 2000,
            last_daily REAL DEFAULT 0,
            streak INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            losses INTEGER DEFAULT 0
        )
    ''')
    conn.commit()
    DB_LOADED = True


async def backup_sqlite_to_cloud(bot):
    global DB_DIRTY
    if not conn:
        return
    conn.commit()
    db_channel = await get_db_channel(bot)
    if not db_channel:
        return

    try:
        async for msg in db_channel.history(limit=20):
            if msg.author == bot.user and "🎰 [DATABASE_BLACKJACK]" in msg.content:
                await msg.delete()
        file = discord.File(DB_FILE)
        await db_channel.send(content="🎰 [DATABASE_BLACKJACK] - Dữ liệu Tài Khoản & Blackjack", file=file)
        DB_DIRTY = False
    except Exception as e:
        print(f"[BJ_DB] Lỗi Backup SQLite: {e}", flush=True)


def ensure_user(user_id):
    uid = str(user_id)
    cursor.execute("SELECT balance, last_daily, streak, wins, losses FROM users WHERE user_id = ?", (uid,))
    row = cursor.fetchone()
    if not row:
        cursor.execute(
            "INSERT INTO users (user_id, balance, last_daily, streak, wins, losses) VALUES (?, ?, 0, 0, 0, 0)",
            (uid, START_BALANCE)
        )
        conn.commit()
        return {"balance": START_BALANCE, "last_daily": 0.0, "streak": 0, "wins": 0, "losses": 0}
    return {
        "balance": row[0],
        "last_daily": row[1],
        "streak": row[2],
        "wins": row[3],
        "losses": row[4]
    }


def update_balance(user_id, delta, win_delta=0, loss_delta=0):
    global DB_DIRTY
    info = ensure_user(user_id)
    new_bal = max(0, info["balance"] + delta)
    cursor.execute('''
        UPDATE users
        SET balance = ?, wins = wins + ?, losses = losses + ?
        WHERE user_id = ?
    ''', (new_bal, win_delta, loss_delta, str(user_id)))
    conn.commit()
    DB_DIRTY = True
    return new_bal


# ==========================================
# LOGIC BỘ BÀI & TÍNH ĐIỂM CHUẨN OWO
# ==========================================
def tao_bo_bai(num_decks: int = 1):
    deck = [(rank, suit) for _ in range(num_decks) for suit in SUITS for rank in RANKS]
    random.shuffle(deck)
    return deck


def tinh_diem(hand):
    total = 0
    aces = 0
    for rank, _ in hand:
        if rank in ["J", "Q", "K"]:
            total += 10
        elif rank == "A":
            total += 11
            aces += 1
        else:
            total += int(rank)

    while total > 21 and aces > 0:
        total -= 10
        aces -= 1

    is_soft = aces > 0
    return total, is_soft


def format_score(total, is_soft):
    return f"{total}*" if is_soft else f"{total}"


def parse_bet(bet_input: str, current_balance: int):
    s = bet_input.strip().lower().replace(",", "").replace(".", "")
    if s in ["all", "allin", "max"]:
        if current_balance <= 0:
            return None, "❌ Bạn đã cháy túi (`0 🪙`)! Dùng `/daily` để nhận trợ cấp."
        return min(current_balance, MAX_BET), None

    if s == "half":
        if current_balance <= 1:
            return None, "❌ Số dư không đủ để chia đôi đặt cược!"
        return min(current_balance // 2, MAX_BET), None

    try:
        if s.endswith("k"):
            val = int(float(s[:-1]) * 1000)
        else:
            val = int(s)
    except ValueError:
        return None, "❌ Số tiền cược không hợp lệ! Nhập số (VD: `500`, `10k`), `half` hoặc `all`."

    if val <= 0:
        return None, "❌ Tiền cược phải lớn hơn `0`!"
    if val > MAX_BET:
        return None, f"❌ Mức cược tối đa mỗi ván là **{MAX_BET:,} 🪙**!"
    if val > current_balance:
        return None, f"❌ Bạn không đủ tiền! Số dư hiện tại: **{current_balance:,} 🪙**."

    return val, None


# ==========================================
# BỘ VẼ LÁ BÀI THẬT & BÀN CHƠI ẢNH TĨNH PNG (PIL)
# ==========================================
_FONT_CACHE = {}
_CARD_FACE_CACHE = {}
_CARD_BACK_CACHE = None
_RENDER_SEQ = 0


def _next_image_filename(prefix: str) -> str:
    global _RENDER_SEQ
    _RENDER_SEQ += 1
    return f"{prefix}_{time.time_ns()}_{_RENDER_SEQ}.png"

PIP_LAYOUTS = {
    "2": [(0.50, 0.25, False), (0.50, 0.75, True)],
    "3": [(0.50, 0.23, False), (0.50, 0.50, False), (0.50, 0.77, True)],
    "4": [(0.34, 0.25, False), (0.66, 0.25, False), (0.34, 0.75, True), (0.66, 0.75, True)],
    "5": [(0.34, 0.25, False), (0.66, 0.25, False), (0.50, 0.50, False), (0.34, 0.75, True), (0.66, 0.75, True)],
    "6": [
        (0.34, 0.24, False), (0.66, 0.24, False),
        (0.34, 0.50, False), (0.66, 0.50, False),
        (0.34, 0.76, True), (0.66, 0.76, True)
    ],
    "7": [
        (0.34, 0.24, False), (0.66, 0.24, False),
        (0.50, 0.37, False),
        (0.34, 0.50, False), (0.66, 0.50, False),
        (0.34, 0.76, True), (0.66, 0.76, True)
    ],
    "8": [
        (0.34, 0.24, False), (0.66, 0.24, False),
        (0.50, 0.37, False),
        (0.34, 0.50, False), (0.66, 0.50, False),
        (0.50, 0.63, True),
        (0.34, 0.76, True), (0.66, 0.76, True)
    ],
    "9": [
        (0.34, 0.22, False), (0.66, 0.22, False),
        (0.34, 0.40, False), (0.66, 0.40, False),
        (0.50, 0.50, False),
        (0.34, 0.60, True), (0.66, 0.60, True),
        (0.34, 0.78, True), (0.66, 0.78, True)
    ],
    "10": [
        (0.34, 0.22, False), (0.66, 0.22, False),
        (0.50, 0.31, False),
        (0.34, 0.40, False), (0.66, 0.40, False),
        (0.34, 0.60, True), (0.66, 0.60, True),
        (0.50, 0.69, True),
        (0.34, 0.78, True), (0.66, 0.78, True)
    ],
}


def get_font(size: int):
    if size in _FONT_CACHE:
        return _FONT_CACHE[size]

    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "arialbd.ttf",
        "seguisb.ttf",
        "DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        try:
            f = ImageFont.truetype(path, size=size)
            _FONT_CACHE[size] = f
            return f
        except Exception:
            pass

    try:
        f = ImageFont.load_default(size=size)
    except TypeError:
        f = ImageFont.load_default()
    _FONT_CACHE[size] = f
    return f


def draw_suit_vector(draw: ImageDraw.ImageDraw, suit: str, cx: float, cy: float, size: float, color: tuple, inverted: bool = False):
    s = size * 0.5
    sign = -1 if inverted else 1

    if suit == "D":
        pts = [
            (cx, cy - s * 1.12),
            (cx + s * 0.85, cy),
            (cx, cy + s * 1.12),
            (cx - s * 0.85, cy),
        ]
        draw.polygon(pts, fill=color)

    elif suit == "H":
        r = s * 0.48
        y_lobe = cy - sign * (s * 0.24)
        draw.ellipse([cx - r * 1.85, y_lobe - r, cx + r * 0.05, y_lobe + r], fill=color)
        draw.ellipse([cx - r * 0.05, y_lobe - r, cx + r * 1.85, y_lobe + r], fill=color)
        tri = [
            (cx - r * 1.76, y_lobe + sign * (r * 0.25)),
            (cx + r * 1.76, y_lobe + sign * (r * 0.25)),
            (cx, cy + sign * (s * 1.05)),
        ]
        draw.polygon(tri, fill=color)

    elif suit == "S":
        r = s * 0.46
        y_lobe = cy + sign * (s * 0.16)
        draw.ellipse([cx - r * 1.82, y_lobe - r, cx + r * 0.05, y_lobe + r], fill=color)
        draw.ellipse([cx - r * 0.05, y_lobe - r, cx + r * 1.82, y_lobe + r], fill=color)
        tri = [
            (cx - r * 1.74, y_lobe - sign * (r * 0.22)),
            (cx + r * 1.74, y_lobe - sign * (r * 0.22)),
            (cx, cy - sign * (s * 1.06)),
        ]
        draw.polygon(tri, fill=color)
        stem = [
            (cx - s * 0.14, cy + sign * (s * 0.25)),
            (cx + s * 0.14, cy + sign * (s * 0.25)),
            (cx + s * 0.36, cy + sign * (s * 1.05)),
            (cx - s * 0.36, cy + sign * (s * 1.05)),
        ]
        draw.polygon(stem, fill=color)

    elif suit == "C":
        r = s * 0.42
        top_y = cy - sign * (s * 0.36)
        bot_y = cy + sign * (s * 0.18)
        draw.ellipse([cx - r, top_y - r, cx + r, top_y + r], fill=color)
        draw.ellipse([cx - r * 1.85, bot_y - r, cx + r * 0.15, bot_y + r], fill=color)
        draw.ellipse([cx - r * 0.15, bot_y - r, cx + r * 1.85, bot_y + r], fill=color)
        draw.ellipse([cx - r * 0.55, cy - r * 0.55, cx + r * 0.55, cy + r * 0.55], fill=color)
        stem = [
            (cx - s * 0.14, cy + sign * (s * 0.22)),
            (cx + s * 0.14, cy + sign * (s * 0.22)),
            (cx + s * 0.36, cy + sign * (s * 1.05)),
            (cx - s * 0.36, cy + sign * (s * 1.05)),
        ]
        draw.polygon(stem, fill=color)


def get_card_back_image(w: int = 150, h: int = 214) -> Image.Image:
    global _CARD_BACK_CACHE
    if _CARD_BACK_CACHE and _CARD_BACK_CACHE.size == (w, h):
        return _CARD_BACK_CACHE

    card = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(card)

    draw.rounded_rectangle([0, 0, w - 1, h - 1], radius=16, fill=(248, 250, 252, 255), outline=(203, 213, 225, 255), width=2)
    pad = 10
    draw.rounded_rectangle([pad, pad, w - 1 - pad, h - 1 - pad], radius=10, fill=(23, 37, 84, 255), outline=(245, 158, 11, 255), width=2)

    step = 16
    for x in range(pad + 6, w - pad - 6, step):
        for y in range(pad + 6, h - pad - 6, step):
            pts = [(x, y - 5), (x + 5, y), (x, y + 5), (x - 5, y)]
            draw.polygon(pts, outline=(59, 130, 246, 170))

    cx, cy = w // 2, h // 2
    draw.ellipse([cx - 26, cy - 26, cx + 26, cy + 26], fill=(30, 58, 138, 255), outline=(251, 191, 36, 255), width=3)
    draw_suit_vector(draw, "S", cx, cy, 24, (251, 191, 36, 255))

    _CARD_BACK_CACHE = card
    return card


def get_card_face_image(rank: str, suit: str, w: int = 150, h: int = 214) -> Image.Image:
    key = (rank, suit, w, h)
    if key in _CARD_FACE_CACHE:
        return _CARD_FACE_CACHE[key]

    card = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(card)

    draw.rounded_rectangle([0, 0, w - 1, h - 1], radius=16, fill=(255, 255, 255, 255), outline=(203, 213, 225, 255), width=2)

    is_red = suit in ("H", "D")
    fg = (220, 38, 38, 255) if is_red else (15, 23, 42, 255)
    tint = (254, 242, 242, 255) if is_red else (241, 245, 249, 255)

    rank_font = get_font(26 if rank != "10" else 23)
    bbox = draw.textbbox((0, 0), rank, font=rank_font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    cx_idx = 22
    draw.text((cx_idx - tw / 2, 11), rank, fill=fg, font=rank_font)
    draw_suit_vector(draw, suit, cx_idx, 11 + th + 14, 17, fg, inverted=False)

    corner_stamp = Image.new("RGBA", (44, 62), (0, 0, 0, 0))
    cdraw = ImageDraw.Draw(corner_stamp)
    cdraw.text((22 - tw / 2, 2), rank, fill=fg, font=rank_font)
    draw_suit_vector(cdraw, suit, 22, 2 + th + 14, 17, fg, inverted=False)
    corner_stamp = corner_stamp.rotate(180)
    card.alpha_composite(corner_stamp, (w - 44, h - 62))

    if rank == "A":
        big_size = 58 if suit == "S" else 52
        draw_suit_vector(draw, suit, w * 0.5, h * 0.5, big_size, fg)
    elif rank in ("J", "Q", "K"):
        fx1, fy1, fx2, fy2 = 34, 34, w - 34, h - 34
        draw.rounded_rectangle([fx1, fy1, fx2, fy2], radius=8, fill=tint, outline=(217, 119, 6, 220), width=2)
        draw_suit_vector(draw, suit, fx1 + 16, fy1 + 18, 18, fg, inverted=False)
        draw_suit_vector(draw, suit, fx2 - 16, fy2 - 18, 18, fg, inverted=True)

        court_font = get_font(56)
        cb = draw.textbbox((0, 0), rank, font=court_font)
        cw, ch = cb[2] - cb[0], cb[3] - cb[1]
        draw.text(((w - cw) / 2, (h - ch) / 2 - 4), rank, fill=fg, font=court_font)
    else:
        for px, py, inv in PIP_LAYOUTS[rank]:
            draw_suit_vector(draw, suit, w * px, h * py, 24, fg, inverted=inv)

    _CARD_FACE_CACHE[key] = card
    return card


def draw_card_slot(img: Image.Image, card: tuple, state: str, slot_cx: int, cards_y: int, card_w: int, card_h: int):
    base_w, base_h = 150, 214
    cur_x = slot_cx - card_w // 2

    shadow = Image.new("RGBA", (card_w + 8, card_h + 8), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle([4, 6, card_w + 4, card_h + 6], radius=14, fill=(0, 0, 0, 115))
    img.alpha_composite(shadow, (cur_x - 2, cards_y))

    raw_card = get_card_face_image(card[0], card[1], base_w, base_h) if state == "up" else get_card_back_image(base_w, base_h)
    resized = raw_card.resize((card_w, card_h), Image.Resampling.LANCZOS) if raw_card.size != (card_w, card_h) else raw_card
    img.alpha_composite(resized, (cur_x, cards_y))


def render_table_png(
    player_name: str,
    bet: int,
    player_hand: list,
    dealer_hand: list,
    p_score_str: str,
    d_score_str: str,
    dealer_hidden: bool,
    banner_text: str = "",
    banner_color: tuple = (245, 158, 11),
) -> discord.File:
    max_cards = max(len(player_hand), len(dealer_hand), 2)
    base_w, base_h = 150, 214
    gap = 20

    if max_cards >= 6:
        scale_fit = 5.2 / max_cards
        card_w = int(base_w * scale_fit)
        card_h = int(base_h * scale_fit)
        gap = max(12, int(gap * scale_fit))
    else:
        card_w, card_h = base_w, base_h

    canvas_w = max(780, 96 + max_cards * card_w + (max_cards - 1) * gap)
    canvas_h = 610 if banner_text else 555

    img = Image.new("RGBA", (canvas_w, canvas_h), (11, 34, 24, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([12, 12, canvas_w - 13, canvas_h - 13], radius=22, fill=(16, 48, 34, 255), outline=(45, 106, 79, 255), width=3)

    mid_y = 278
    draw.line([(36, mid_y), (canvas_w - 36, mid_y)], fill=(45, 106, 79, 180), width=2)

    header_font = get_font(22)
    badge_font = get_font(21)

    def draw_row(title: str, score_str: str, hand: list, states: list, top_y: int):
        draw.text((38, top_y), title, fill=(226, 232, 240, 255), font=header_font)

        score_label = f"ĐIỂM: {score_str}"
        sb = draw.textbbox((0, 0), score_label, font=badge_font)
        sw, sh = sb[2] - sb[0], sb[3] - sb[1]
        bx2 = canvas_w - 38
        bx1 = bx2 - sw - 28
        by1 = top_y - 3
        by2 = by1 + sh + 12
        draw.rounded_rectangle([bx1, by1, bx2, by2], radius=12, fill=(15, 23, 42, 220), outline=(245, 158, 11, 220), width=2)
        draw.text((bx1 + 14, by1 + 5), score_label, fill=(251, 191, 36, 255), font=badge_font)

        n = len(hand)
        row_w = n * card_w + max(0, n - 1) * gap
        start_x = (canvas_w - row_w) // 2
        cards_y = top_y + 38

        for idx, (card, state) in enumerate(zip(hand, states)):
            slot_cx = start_x + idx * (card_w + gap) + card_w // 2
            draw_card_slot(img, card, state, slot_cx, cards_y, card_w, card_h)

    d_states = ["down" if (dealer_hidden and i == 1) else "up" for i in range(len(dealer_hand))]
    p_states = ["up"] * len(player_hand)

    draw_row("🤖 NHÀ CÁI (DEALER)", d_score_str, dealer_hand, d_states, top_y=24)
    safe_name = player_name[:22]
    draw_row(f"👤 {safe_name.upper()} • CƯỢC {bet:,}", p_score_str, player_hand, p_states, top_y=294)

    if banner_text:
        b_font = get_font(22)
        bb = draw.textbbox((0, 0), banner_text, font=b_font)
        bw, bh = bb[2] - bb[0], bb[3] - bb[1]
        by1 = canvas_h - 56
        by2 = canvas_h - 18
        draw.rounded_rectangle([36, by1, canvas_w - 36, by2], radius=12, fill=(15, 23, 42, 235), outline=banner_color + (255,), width=2)
        draw.text(((canvas_w - bw) / 2, by1 + (by2 - by1 - bh) / 2 - 2), banner_text, fill=(255, 255, 255, 255), font=b_font)

    png_buf = io.BytesIO()
    img.convert("RGB").save(png_buf, format="PNG")
    png_buf.seek(0)
    return discord.File(png_buf, filename=_next_image_filename("bj"))


# ==========================================
# BỘ VẼ BÀN BLACKJACK CASINO NHIỀU NGƯỜI VS DEALER (PNG TĨNH)
# ==========================================
def _format_hand_text(hand: list, hide_second: bool = False) -> str:
    suit_sym = {"S": "♠", "H": "♥", "D": "♦", "C": "♣"}
    parts = []
    for i, (rank, suit) in enumerate(hand):
        if hide_second and i == 1:
            parts.append("🂠 ?")
        else:
            parts.append(f"{rank}{suit_sym.get(suit, suit)}")
    return " ".join(parts)


def render_pvp_table_png(
    state_obj,
    scores_map: dict,
    banner_text: str = "",
    banner_color: tuple = (245, 158, 11),
) -> discord.File:
    dealer_tag_map = {
        "waiting": "DANG UP BAI" if state_obj.dealer_hidden else "MO BAI",
        "stood": "DA DUNG",
        "bust": "QUAC",
        "blackjack": "BLACKJACK",
    }
    dealer_states = ["down" if (state_obj.dealer_hidden and i == 1) else "up" for i in range(len(state_obj.dealer_hand))]
    dealer_row = {
        "kind": "dealer",
        "name": "NHA CAI (DEALER)",
        "tag": dealer_tag_map.get(state_obj.dealer_status, state_obj.dealer_status.upper()),
        "active": False,
        "outcome": "bust" if state_obj.dealer_status == "bust" else ("dealer_bj" if state_obj.dealer_status == "blackjack" else "dealer"),
        "hand": state_obj.dealer_hand,
        "states": dealer_states,
        "score_str": state_obj.get_dealer_score_str(),
    }

    player_rows = []
    tag_map = {
        "waiting": "CHO LUOT",
        "playing": "DANG DANH",
        "stood": "DA DAN BAI",
        "bust": "QUAC",
        "blackjack": "BLACKJACK",
    }
    for idx, p in enumerate(state_obj.players):
        uid = p.id
        hand = state_obj.hands[uid]
        st = state_obj.statuses[uid]
        outcome = state_obj.outcomes.get(uid, {}).get("result")

        if state_obj.finished and outcome == "win":
            tag_text = f"THANG (+{state_obj.bet:,} XU)"
        elif state_obj.finished and outcome == "push":
            tag_text = "HOA (HOAN CUOC)"
        elif state_obj.finished and outcome == "lose":
            tag_text = f"QUAC • -{state_obj.bet:,} XU" if st == "bust" else f"THUA (-{state_obj.bet:,} XU)"
        else:
            tag_text = tag_map.get(st, st.upper())

        player_rows.append({
            "kind": "player",
            "name": p.display_name,
            "tag": tag_text,
            "active": (not state_obj.finished and idx == state_obj.turn_idx),
            "outcome": outcome if state_obj.finished else ("bust" if st == "bust" else ("blackjack" if st == "blackjack" else None)),
            "hand": hand,
            "states": ["up"] * len(hand),
            "score_str": scores_map[uid],
        })

    rows_data = [dealer_row] + player_rows
    n_players = len(player_rows)
    total_rows = len(rows_data)
    max_cards = max(max(len(r["hand"]) for r in rows_data), 2)

    if total_rows <= 3:
        card_w, card_h = 118, 168
        row_h = 222
    elif total_rows <= 4:
        card_w, card_h = 104, 148
        row_h = 198
    else:
        card_w, card_h = 90, 128
        row_h = 174

    gap = 14
    if max_cards >= 6:
        fit = 5.4 / max_cards
        card_w = int(card_w * fit)
        card_h = int(card_h * fit)
        gap = max(8, int(gap * fit))

    canvas_w = max(840, 96 + max_cards * card_w + (max_cards - 1) * gap)
    top_bar_h = 56
    divider_gap = 16
    bot_bar_h = 58 if banner_text else 14
    canvas_h = top_bar_h + total_rows * row_h + divider_gap + bot_bar_h

    img = Image.new("RGBA", (canvas_w, canvas_h), (11, 34, 24, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([10, 10, canvas_w - 11, canvas_h - 11], radius=20, fill=(16, 48, 34, 255), outline=(45, 106, 79, 255), width=3)

    title_font = get_font(21)
    header_txt = f"BLACKJACK CASINO ({n_players} NGUOI VS DEALER)  •  CUOC: {state_obj.bet:,} XU/NGUOI"
    hb = draw.textbbox((0, 0), header_txt, font=title_font)
    hw = hb[2] - hb[0]
    draw.text(((canvas_w - hw) / 2, 18), header_txt, fill=(251, 191, 36, 255), font=title_font)

    name_font = get_font(20)
    badge_font = get_font(19)

    for idx, r in enumerate(rows_data):
        ry1 = top_bar_h + idx * row_h + (divider_gap if idx > 0 else 0)
        ry2 = ry1 + row_h - 8

        if idx == 1:
            div_y = top_bar_h + row_h + 4
            draw.line([(32, div_y), (canvas_w - 32, div_y)], fill=(245, 158, 11, 150), width=2)

        outcome = r.get("outcome")
        if r["kind"] == "dealer":
            if outcome == "bust":
                box_fill, box_outline, bw = (69, 20, 26, 210), (239, 68, 68, 220), 2
            elif outcome == "dealer_bj":
                box_fill, box_outline, bw = (76, 29, 36, 225), (251, 191, 36, 240), 3
            else:
                box_fill, box_outline, bw = (15, 32, 42, 225), (245, 158, 11, 200), 2
        elif outcome == "win":
            box_fill, box_outline, bw = (20, 83, 45, 225), (34, 197, 94, 255), 3
        elif outcome == "push":
            box_fill, box_outline, bw = (51, 65, 85, 210), (148, 163, 184, 230), 2
        elif outcome in ("lose", "bust"):
            box_fill, box_outline, bw = (69, 20, 26, 195), (239, 68, 68, 190), 2
        elif r.get("active"):
            box_fill, box_outline, bw = (30, 58, 47, 235), (251, 191, 36, 255), 3
        elif outcome == "blackjack":
            box_fill, box_outline, bw = (20, 68, 42, 220), (250, 204, 21, 240), 2
        else:
            box_fill, box_outline, bw = (13, 40, 28, 210), (45, 106, 79, 200), 2

        draw.rounded_rectangle([24, ry1, canvas_w - 24, ry2], radius=14, fill=box_fill, outline=box_outline, width=bw)

        if r["kind"] == "dealer":
            left_label = f"{r['name']}  [{r['tag']}]"
            name_color = (251, 191, 36, 255)
        else:
            prefix = "▶ " if r.get("active") else ("★ " if outcome == "win" else "• ")
            safe_name = r["name"][:20].upper()
            left_label = f"{prefix}{safe_name}  [{r['tag']}]"
            if r.get("active"):
                name_color = (253, 224, 71, 255)
            elif outcome == "win":
                name_color = (134, 239, 172, 255)
            elif outcome == "lose" or outcome == "bust":
                name_color = (252, 165, 165, 255)
            else:
                name_color = (226, 232, 240, 255)

        draw.text((38, ry1 + 10), left_label, fill=name_color, font=name_font)

        score_label = f"DIEM: {r['score_str']}"
        sb = draw.textbbox((0, 0), score_label, font=badge_font)
        sw, sh = sb[2] - sb[0], sb[3] - sb[1]
        bx2 = canvas_w - 38
        bx1 = bx2 - sw - 24
        by1 = ry1 + 7
        by2 = by1 + sh + 10
        draw.rounded_rectangle([bx1, by1, bx2, by2], radius=10, fill=(15, 23, 42, 225), outline=(245, 158, 11, 210), width=2)
        draw.text((bx1 + 12, by1 + 4), score_label, fill=(251, 191, 36, 255), font=badge_font)

        hand = r["hand"]
        n = len(hand)
        row_w = n * card_w + max(0, n - 1) * gap
        start_x = (canvas_w - row_w) // 2
        cards_y = ry1 + 42

        for c_idx, (card, state) in enumerate(zip(hand, r["states"])):
            slot_cx = start_x + c_idx * (card_w + gap) + card_w // 2
            draw_card_slot(img, card, state, slot_cx, cards_y, card_w, card_h)

    if banner_text:
        b_font = get_font(20)
        bb = draw.textbbox((0, 0), banner_text, font=b_font)
        bw, bh = bb[2] - bb[0], bb[3] - bb[1]
        by1 = canvas_h - 48
        by2 = canvas_h - 14
        draw.rounded_rectangle([24, by1, canvas_w - 24, by2], radius=12, fill=(15, 23, 42, 240), outline=banner_color + (255,), width=2)
        draw.text(((canvas_w - bw) / 2, by1 + (by2 - by1 - bh) / 2 - 2), banner_text, fill=(255, 255, 255, 255), font=b_font)

    png_buf = io.BytesIO()
    img.convert("RGB").save(png_buf, format="PNG")
    png_buf.seek(0)
    return discord.File(png_buf, filename=_next_image_filename("bjcasino"))


# ==========================================
# CHẾ ĐỘ 1: ĐẤU VỚI NHÀ CÁI (SOLO DEALER)
# ==========================================
class BlackjackView(discord.ui.View):
    def __init__(self, bot, user: discord.User, bet: int, channel_id: int):
        super().__init__(timeout=GAME_TIMEOUT_SEC)
        self.bot = bot
        self.user = user
        self.bet = bet
        self.channel_id = channel_id
        self.lock = asyncio.Lock()
        self.finished = False
        self.message = None

        self.deck = tao_bo_bai()
        self.player_hand = [self.deck.pop(), self.deck.pop()]
        self.dealer_hand = [self.deck.pop(), self.deck.pop()]

    def finish_cleanup(self):
        self.finished = True
        for item in self.children:
            item.disabled = True
        active_bj_games.discard(self.user.id)
        user_active_views.pop(self.user.id, None)
        self.stop()

    def build_embed(self, status_text: str, color: discord.Color, image_filename: str = None):
        embed = discord.Embed(description=status_text, color=color)
        embed.set_author(
            name=f"{self.user.display_name} • Bàn Cược Blackjack ({self.bet:,} 🪙)",
            icon_url=self.user.display_avatar.url
        )
        if image_filename:
            embed.set_image(url=f"attachment://{image_filename}")

        if not self.finished:
            embed.set_footer(text=f"Bấm nút bên dưới hoặc gõ hit / stand • Cooldown {int(GAME_TIMEOUT_SEC)}s")
        else:
            bal = ensure_user(self.user.id)["balance"]
            embed.set_footer(text=f"Số dư hiện tại: {bal:,} 🪙")
        return embed

    def build_initial_turn(self):
        p_total, p_soft = tinh_diem(self.player_hand)
        d_total, d_soft = tinh_diem(self.dealer_hand)

        if p_total == 21 or d_total == 21:
            self.finish_cleanup()
            if p_total == 21 and d_total == 21:
                update_balance(self.user.id, self.bet)
                status = f"🤝 **CẢ HAI CÙNG BLACKJACK!** Hòa tiền, hoàn lại **{self.bet:,} 🪙**."
                color = discord.Color.light_grey()
                banner, b_col = "HOA TIEN - CA HAI CUNG BLACKJACK (21)", (148, 163, 184)
            elif p_total == 21:
                payout = self.bet * 2
                update_balance(self.user.id, payout, win_delta=1)
                status = f"🎉 **BLACKJACK!** Bạn thắng ngay lập tức và nhận **{payout:,} 🪙** (`+{self.bet:,} 🪙`)!"
                color = discord.Color.green()
                banner, b_col = f"BLACKJACK! BAN THANG +{self.bet:,} XU", (34, 197, 94)
            else:
                update_balance(self.user.id, 0, loss_delta=1)
                status = f"💀 **NHÀ CÁI CÓ BLACKJACK!** Bạn thua và mất **{self.bet:,} 🪙**."
                color = discord.Color.red()
                banner, b_col = f"NHA CAI BLACKJACK! BAN THUA -{self.bet:,} XU", (239, 68, 68)

            png_file, fname = None, None
            if PIL_AVAILABLE:
                png_file = render_table_png(
                    player_name=self.user.display_name,
                    bet=self.bet,
                    player_hand=self.player_hand,
                    dealer_hand=self.dealer_hand,
                    p_score_str=format_score(p_total, p_soft),
                    d_score_str=format_score(d_total, d_soft),
                    dealer_hidden=False,
                    banner_text=banner,
                    banner_color=b_col,
                )
                fname = png_file.filename

            return self.build_embed(status, color, fname), png_file, True

        d1_val, d1_soft = tinh_diem([self.dealer_hand[0]])
        status = "Chọn **Rút bài (Hit)** hoặc **Dằn bài (Stand)** để tiếp tục."
        png_file, fname = None, None
        if PIL_AVAILABLE:
            png_file = render_table_png(
                player_name=self.user.display_name,
                bet=self.bet,
                player_hand=self.player_hand,
                dealer_hand=self.dealer_hand,
                p_score_str=format_score(p_total, p_soft),
                d_score_str=f"{format_score(d1_val, d1_soft)} + ?",
                dealer_hidden=True,
            )
            fname = png_file.filename

        return self.build_embed(status, discord.Color.gold(), fname), png_file, False

    async def _do_hit_locked(self):
        if self.finished:
            return None, None

        d1_val, d1_soft = tinh_diem([self.dealer_hand[0]])
        prev_d_str = f"{format_score(d1_val, d1_soft)} + ?"

        self.player_hand.append(self.deck.pop())
        p_total, p_soft = tinh_diem(self.player_hand)

        if p_total > 21:
            self.finish_cleanup()
            update_balance(self.user.id, 0, loss_delta=1)
            d_total, d_soft = tinh_diem(self.dealer_hand)
            status = f"💥 **QUẮC ({p_total} điểm)!** Bạn đã thua và mất **{self.bet:,} 🪙**."

            png_file, fname = None, None
            if PIL_AVAILABLE:
                png_file = render_table_png(
                    player_name=self.user.display_name,
                    bet=self.bet,
                    player_hand=self.player_hand,
                    dealer_hand=self.dealer_hand,
                    p_score_str=format_score(p_total, p_soft),
                    d_score_str=format_score(d_total, d_soft),
                    dealer_hidden=False,
                    banner_text=f"QUAC ({p_total} DIEM)! BAN THUA -{self.bet:,} XU",
                    banner_color=(239, 68, 68),
                )
                fname = png_file.filename

            return self.build_embed(status, discord.Color.red(), fname), png_file

        if p_total == 21:
            return await self._resolve_dealer_locked()

        status = "Bạn vừa rút thêm 1 lá. Chọn **Rút bài** hoặc **Dằn bài**."
        png_file, fname = None, None
        if PIL_AVAILABLE:
            png_file = render_table_png(
                player_name=self.user.display_name,
                bet=self.bet,
                player_hand=self.player_hand,
                dealer_hand=self.dealer_hand,
                p_score_str=format_score(p_total, p_soft),
                d_score_str=prev_d_str,
                dealer_hidden=True,
            )
            fname = png_file.filename

        return self.build_embed(status, discord.Color.gold(), fname), png_file

    async def do_hit(self):
        async with self.lock:
            return await self._do_hit_locked()

    async def do_stand(self):
        async with self.lock:
            if self.finished:
                return None, None
            return await self._resolve_dealer_locked()

    async def _resolve_dealer_locked(self):
        self.finish_cleanup()
        p_total, p_soft = tinh_diem(self.player_hand)
        d_total, d_soft = tinh_diem(self.dealer_hand)

        while d_total < 17:
            self.dealer_hand.append(self.deck.pop())
            d_total, d_soft = tinh_diem(self.dealer_hand)

        if d_total > 21:
            payout = self.bet * 2
            update_balance(self.user.id, payout, win_delta=1)
            status = f"🎉 **NHÀ CÁI QUẮC ({d_total} điểm)!** Bạn thắng **{payout:,} 🪙** (`+{self.bet:,} 🪙`)!"
            color = discord.Color.green()
            banner, b_col = f"NHA CAI QUAC ({d_total})! BAN THANG +{self.bet:,} XU", (34, 197, 94)
        elif p_total > d_total:
            payout = self.bet * 2
            update_balance(self.user.id, payout, win_delta=1)
            status = f"🏆 **BẠN THẮNG ({p_total} vs {d_total})!** Nhận được **{payout:,} 🪙** (`+{self.bet:,} 🪙`)!"
            color = discord.Color.green()
            banner, b_col = f"BAN THANG ({p_total} VS {d_total})! +{self.bet:,} XU", (34, 197, 94)
        elif p_total < d_total:
            update_balance(self.user.id, 0, loss_delta=1)
            status = f"💀 **BẠN THUA ({p_total} vs {d_total})!** Mất **{self.bet:,} 🪙**."
            color = discord.Color.red()
            banner, b_col = f"BAN THUA ({p_total} VS {d_total})! -{self.bet:,} XU", (239, 68, 68)
        else:
            update_balance(self.user.id, self.bet)
            status = f"🤝 **HÒA ({p_total} vs {d_total})!** Hoàn lại **{self.bet:,} 🪙**."
            color = discord.Color.light_grey()
            banner, b_col = f"HOA TIEN ({p_total} VS {d_total})!", (148, 163, 184)

        png_file, fname = None, None
        if PIL_AVAILABLE:
            png_file = render_table_png(
                player_name=self.user.display_name,
                bet=self.bet,
                player_hand=self.player_hand,
                dealer_hand=self.dealer_hand,
                p_score_str=format_score(p_total, p_soft),
                d_score_str=format_score(d_total, d_soft),
                dealer_hidden=False,
                banner_text=banner,
                banner_color=b_col,
            )
            fname = png_file.filename

        return self.build_embed(status, color, fname), png_file

    async def handle_chat_command(self, cmd: str):
        if cmd in ["hit", "h", "rut", "rút"]:
            is_hit = True
        elif cmd in ["stand", "s", "dan", "dằn"]:
            is_hit = False
        else:
            return

        async with self.lock:
            if self.finished:
                return
            embed, png_file = await (self._do_hit_locked() if is_hit else self._resolve_dealer_locked())
            if embed and self.message:
                try:
                    kwargs = {"embed": embed, "view": None if self.finished else self}
                    if png_file:
                        kwargs["attachments"] = [png_file]
                    await self.message.edit(**kwargs)
                except Exception:
                    pass

    @discord.ui.button(label="👊 Rút bài (Hit)", style=discord.ButtonStyle.primary)
    async def btn_hit(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Đây không phải bàn chơi của bạn!", ephemeral=True, delete_after=3.0)
            return

        await interaction.response.defer()
        async with self.lock:
            embed, png_file = await self._do_hit_locked()
            if embed:
                kwargs = {"embed": embed, "view": None if self.finished else self}
                if png_file:
                    kwargs["attachments"] = [png_file]
                await interaction.edit_original_response(**kwargs)

    @discord.ui.button(label="🛑 Dằn bài (Stand)", style=discord.ButtonStyle.secondary)
    async def btn_stand(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Đây không phải bàn chơi của bạn!", ephemeral=True, delete_after=3.0)
            return

        await interaction.response.defer()
        async with self.lock:
            if self.finished:
                return
            embed, png_file = await self._resolve_dealer_locked()
            if embed:
                kwargs = {"embed": embed, "view": None}
                if png_file:
                    kwargs["attachments"] = [png_file]
                await interaction.edit_original_response(**kwargs)

    async def on_timeout(self):
        async with self.lock:
            if self.finished:
                return
            self.finish_cleanup()
            update_balance(self.user.id, 0, loss_delta=1)
            if self.message:
                try:
                    embed = self.build_embed(
                        f"⌛ **HẾT THỜI GIAN ({int(GAME_TIMEOUT_SEC)}s)!** Bạn bỏ bàn và mất **{self.bet:,} 🪙**.",
                        discord.Color.dark_grey(),
                        image_filename=None
                    )
                    await self.message.edit(embed=embed, view=None, attachments=[])
                except Exception:
                    pass


# ==========================================
# CHẾ ĐỘ 2: BÀN CASINO NHIỀU NGƯỜI CƯỢC THEO DEALER (2-5 NGƯỜI)
# ==========================================
class PvPGameState:
    def __init__(self, bot, players: list, bet: int, channel_id: int):
        self.bot = bot
        self.players = players
        self.bet = bet
        self.channel_id = channel_id
        self.lock = asyncio.Lock()
        self.finished = False
        self.message = None
        self.active_view = None
        self.turn_idx = 0
        self.outcomes = {}

        self.num_decks = 2 if len(players) >= 3 else 1
        self.deck = tao_bo_bai(num_decks=self.num_decks)
        self.dealer_hand = [self._draw_card(), self._draw_card()]
        self.dealer_hidden = True
        self.dealer_status = "waiting"
        self.hands = {p.id: [self._draw_card(), self._draw_card()] for p in players}
        self.statuses = {p.id: "waiting" for p in players}

    def _draw_card(self):
        if not self.deck:
            self.deck = tao_bo_bai(num_decks=self.num_decks)
        return self.deck.pop()

    def get_dealer_score_str(self):
        if self.dealer_hidden:
            v1, s1 = tinh_diem([self.dealer_hand[0]])
            return f"{format_score(v1, s1)} + ?"
        d_tot, d_soft = tinh_diem(self.dealer_hand)
        return format_score(d_tot, d_soft)

    def get_scores_snapshot(self):
        snap = {}
        for p in self.players:
            tot, soft = tinh_diem(self.hands[p.id])
            snap[p.id] = format_score(tot, soft)
        return snap

    def _replace_active_view(self, new_view):
        if self.active_view is not None and self.active_view is not new_view:
            self.active_view.stop()
        self.active_view = new_view
        return new_view

    def cleanup(self):
        self.finished = True
        self._replace_active_view(None)
        for p in self.players:
            active_bj_games.discard(p.id)
            user_active_views.pop(p.id, None)

    def build_embed(self, status_text: str, color: discord.Color, image_filename: str = None):
        n = len(self.players)
        if not PIL_AVAILABLE:
            lines = [f"🤖 **Nhà Cái:** `{_format_hand_text(self.dealer_hand, hide_second=self.dealer_hidden)}` (**{self.get_dealer_score_str()}**)"]
            for p in self.players:
                tot, soft = tinh_diem(self.hands[p.id])
                lines.append(f"• {p.display_name}: `{_format_hand_text(self.hands[p.id])}` (**{format_score(tot, soft)}**)")
            status_text = f"{status_text}\n\n" + "\n".join(lines)

        embed = discord.Embed(description=status_text, color=color)
        embed.set_author(
            name=f"🎰 Blackjack Casino ({n} người vs Nhà Cái) • Cược: {self.bet:,} 🪙/người",
            icon_url=self.players[0].display_avatar.url
        )
        if image_filename:
            embed.set_image(url=f"attachment://{image_filename}")

        if not self.finished:
            cur_p = self.players[self.turn_idx]
            embed.set_footer(text=f"Lượt của {cur_p.display_name} • Bấm nút hoặc gõ hit / stand (Cooldown {int(GAME_TIMEOUT_SEC)}s)")
        else:
            embed.set_footer(text=f"Ván đấu {n} người vs Nhà Cái đã kết thúc • Mỗi người thắng/thua độc lập theo Dealer")
        return embed

    def _build_turn_message(self, status: str):
        scores = self.get_scores_snapshot()
        png_file, fname = None, None
        if PIL_AVAILABLE:
            png_file = render_pvp_table_png(state_obj=self, scores_map=scores)
            fname = png_file.filename
        view = self._replace_active_view(BlackjackPvPTurnView(self))
        return self.build_embed(status, discord.Color.gold(), fname), png_file, view

    def start_match(self):
        d_tot, _ = tinh_diem(self.dealer_hand)
        if d_tot == 21:
            for p in self.players:
                if tinh_diem(self.hands[p.id])[0] == 21:
                    self.statuses[p.id] = "blackjack"
            return self._finalize_match(dealer_natural_bj=True)

        bj_mentions = []
        while self.turn_idx < len(self.players):
            cur_p = self.players[self.turn_idx]
            tot, _ = tinh_diem(self.hands[cur_p.id])
            if tot == 21:
                self.statuses[cur_p.id] = "blackjack"
                bj_mentions.append(cur_p.mention)
                self.turn_idx += 1
            else:
                self.statuses[cur_p.id] = "playing"
                break

        if self.turn_idx >= len(self.players):
            return self._finalize_match(dealer_natural_bj=False)

        cur_p = self.players[self.turn_idx]
        prefix = f"🎉 {', '.join(bj_mentions)} có **BLACKJACK**! " if bj_mentions else ""
        status = f"{prefix}🎯 Đến lượt {cur_p.mention} đấu với Nhà Cái (**{self.get_dealer_score_str()}**)! Chọn **Rút bài (Hit)** hoặc **Dằn bài (Stand)**."
        return self._build_turn_message(status)

    def _advance_to_next_player(self, note: str = ""):
        self.turn_idx += 1
        bj_mentions = []
        while self.turn_idx < len(self.players):
            nxt_p = self.players[self.turn_idx]
            tot, _ = tinh_diem(self.hands[nxt_p.id])
            if tot == 21:
                self.statuses[nxt_p.id] = "blackjack"
                bj_mentions.append(nxt_p.mention)
                self.turn_idx += 1
            else:
                self.statuses[nxt_p.id] = "playing"
                break

        if self.turn_idx >= len(self.players):
            return self._finalize_match(dealer_natural_bj=False)

        nxt_p = self.players[self.turn_idx]
        parts = []
        if note:
            parts.append(note)
        if bj_mentions:
            parts.append(f"🎉 {', '.join(bj_mentions)} có **BLACKJACK**!")
        parts.append(f"🎯 Lượt kế tiếp: {nxt_p.mention}! Chọn **Rút bài (Hit)** hoặc **Dằn bài (Stand)**.")
        return self._build_turn_message(" ".join(parts))

    def _finalize_match(self, dealer_natural_bj: bool = False):
        self.cleanup()
        self.dealer_hidden = False

        d_tot, d_soft = tinh_diem(self.dealer_hand)
        has_standing_player = any(self.statuses[p.id] == "stood" for p in self.players)
        if not dealer_natural_bj and has_standing_player:
            while d_tot < 17:
                self.dealer_hand.append(self._draw_card())
                d_tot, d_soft = tinh_diem(self.dealer_hand)

        if dealer_natural_bj:
            self.dealer_status = "blackjack"
            dealer_header = "💀 **NHÀ CÁI CÓ BLACKJACK (21)!** Mở bài toàn bàn."
        elif d_tot > 21:
            self.dealer_status = "bust"
            dealer_header = f"🎉 **NHÀ CÁI QUẮC ({d_tot} điểm)!** So bài từng người chơi."
        else:
            self.dealer_status = "stood"
            dealer_header = f"🏁 **KẾT THÚC VÁN ĐẤU!** Nhà Cái đạt **{format_score(d_tot, d_soft)} điểm**."

        wins = pushes = losses = 0
        summary_lines = []
        for p in self.players:
            uid = p.id
            p_tot, _ = tinh_diem(self.hands[uid])
            st = self.statuses[uid]

            if st == "bust":
                result = "lose"
                update_balance(uid, 0, loss_delta=1)
                losses += 1
                summary_lines.append(f"💥 {p.mention} — **THUA** *(Quắc `{p_tot}`)* → mất **{self.bet:,} 🪙**")
            elif dealer_natural_bj:
                if st == "blackjack":
                    result = "push"
                    update_balance(uid, self.bet)
                    pushes += 1
                    summary_lines.append(f"🤝 {p.mention} — **HÒA** *(Cùng Blackjack 21)* → hoàn **{self.bet:,} 🪙**")
                else:
                    result = "lose"
                    update_balance(uid, 0, loss_delta=1)
                    losses += 1
                    summary_lines.append(f"💀 {p.mention} — **THUA** *(`{p_tot}` vs Blackjack)* → mất **{self.bet:,} 🪙**")
            elif st == "blackjack":
                result = "win"
                payout = self.bet * 2
                update_balance(uid, payout, win_delta=1)
                wins += 1
                summary_lines.append(f"🎉 {p.mention} — **BLACKJACK THẮNG** *(`21` vs `{d_tot}`)* → nhận **{payout:,} 🪙** (`+{self.bet:,}`)")
            elif d_tot > 21:
                result = "win"
                payout = self.bet * 2
                update_balance(uid, payout, win_delta=1)
                wins += 1
                summary_lines.append(f"🏆 {p.mention} — **THẮNG** *(`{p_tot}` vs Nhà Cái quắc `{d_tot}`)* → nhận **{payout:,} 🪙** (`+{self.bet:,}`)")
            elif p_tot > d_tot:
                result = "win"
                payout = self.bet * 2
                update_balance(uid, payout, win_delta=1)
                wins += 1
                summary_lines.append(f"🏆 {p.mention} — **THẮNG** *(`{p_tot}` vs `{d_tot}`)* → nhận **{payout:,} 🪙** (`+{self.bet:,}`)")
            elif p_tot < d_tot:
                result = "lose"
                update_balance(uid, 0, loss_delta=1)
                losses += 1
                summary_lines.append(f"💀 {p.mention} — **THUA** *(`{p_tot}` vs `{d_tot}`)* → mất **{self.bet:,} 🪙**")
            else:
                result = "push"
                update_balance(uid, self.bet)
                pushes += 1
                summary_lines.append(f"🤝 {p.mention} — **HÒA** *(`{p_tot}` vs `{d_tot}`)* → hoàn **{self.bet:,} 🪙**")

            self.outcomes[uid] = {"result": result}

        if wins > losses:
            color, b_col = discord.Color.green(), (34, 197, 94)
        elif losses > wins:
            color, b_col = discord.Color.red(), (239, 68, 68)
        else:
            color, b_col = discord.Color.light_grey(), (148, 163, 184)

        d_label = "BLACKJACK 21" if dealer_natural_bj else (f"QUAC {d_tot}" if d_tot > 21 else f"{format_score(d_tot, d_soft)} DIEM")
        banner = f"NHA CAI: {d_label}  |  THANG: {wins} • HOA: {pushes} • THUA: {losses}"
        status = dealer_header + "\n" + "\n".join(summary_lines)

        final_scores = self.get_scores_snapshot()
        png_file, fname = None, None
        if PIL_AVAILABLE:
            png_file = render_pvp_table_png(
                state_obj=self,
                scores_map=final_scores,
                banner_text=banner,
                banner_color=b_col,
            )
            fname = png_file.filename

        return self.build_embed(status, color, fname), png_file, None

    def _player_hit_locked(self, user_id: int):
        if self.finished or self.players[self.turn_idx].id != user_id:
            return None, None, None

        cur_p = self.players[self.turn_idx]
        self.hands[user_id].append(self._draw_card())
        tot, soft = tinh_diem(self.hands[user_id])

        if tot > 21:
            self.statuses[user_id] = "bust"
            return self._advance_to_next_player(note=f"💥 {cur_p.mention} bị **QUẮC (`{tot}` điểm)**!")

        if tot == 21:
            self.statuses[user_id] = "stood"
            return self._advance_to_next_player(note=f"✨ {cur_p.mention} đạt **21 điểm** và tự động dằn bài!")

        status = f"🎴 {cur_p.mention} vừa rút thêm 1 lá (`{format_score(tot, soft)}` điểm). Tiếp tục **Rút bài** hoặc **Dằn bài**."
        return self._build_turn_message(status)

    def _player_stand_locked(self, user_id: int):
        if self.finished or self.players[self.turn_idx].id != user_id:
            return None, None, None

        cur_p = self.players[self.turn_idx]
        tot, soft = tinh_diem(self.hands[user_id])
        self.statuses[user_id] = "stood"
        return self._advance_to_next_player(note=f"🛑 {cur_p.mention} dằn bài ở `{format_score(tot, soft)}` điểm.")

    async def player_hit(self, user_id: int):
        async with self.lock:
            return self._player_hit_locked(user_id)

    async def player_stand(self, user_id: int):
        async with self.lock:
            return self._player_stand_locked(user_id)

    async def handle_chat_command(self, cmd: str, author_id: int):
        if cmd in ["hit", "h", "rut", "rút"]:
            is_hit = True
        elif cmd in ["stand", "s", "dan", "dằn"]:
            is_hit = False
        else:
            return

        async with self.lock:
            if self.finished or self.players[self.turn_idx].id != author_id:
                return
            embed, png_file, view = self._player_hit_locked(author_id) if is_hit else self._player_stand_locked(author_id)
            if embed and self.message:
                try:
                    kwargs = {"embed": embed, "view": view}
                    if png_file:
                        kwargs["attachments"] = [png_file]
                    await self.message.edit(**kwargs)
                except Exception:
                    pass


class BlackjackPvPTurnView(discord.ui.View):
    def __init__(self, state_obj: PvPGameState):
        super().__init__(timeout=GAME_TIMEOUT_SEC)
        self.state = state_obj
        self.turn_user_id = state_obj.players[state_obj.turn_idx].id
        self._handled = False

    @discord.ui.button(label="👊 Rút bài (Hit)", style=discord.ButtonStyle.primary)
    async def btn_hit(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.turn_user_id:
            await interaction.response.send_message("❌ Chưa tới lượt của bạn!", ephemeral=True, delete_after=3.0)
            return

        if self._handled or self.state.active_view is not self:
            await interaction.response.defer()
            return

        self._handled = True
        self.stop()
        await interaction.response.defer()
        async with self.state.lock:
            if self.state.active_view is not self:
                return
            embed, png_file, next_view = self.state._player_hit_locked(interaction.user.id)
            if embed:
                kwargs = {"embed": embed, "view": next_view}
                if png_file:
                    kwargs["attachments"] = [png_file]
                await interaction.edit_original_response(**kwargs)

    @discord.ui.button(label="🛑 Dằn bài (Stand)", style=discord.ButtonStyle.secondary)
    async def btn_stand(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.turn_user_id:
            await interaction.response.send_message("❌ Chưa tới lượt của bạn!", ephemeral=True, delete_after=3.0)
            return

        if self._handled or self.state.active_view is not self:
            await interaction.response.defer()
            return

        self._handled = True
        self.stop()
        await interaction.response.defer()
        async with self.state.lock:
            if self.state.active_view is not self:
                return
            embed, png_file, next_view = self.state._player_stand_locked(interaction.user.id)
            if embed:
                kwargs = {"embed": embed, "view": next_view}
                if png_file:
                    kwargs["attachments"] = [png_file]
                await interaction.edit_original_response(**kwargs)

    async def on_timeout(self):
        async with self.state.lock:
            if (
                self._handled
                or self.state.active_view is not self
                or self.state.finished
                or self.state.players[self.state.turn_idx].id != self.turn_user_id
            ):
                return
            self._handled = True
            embed, png_file, next_view = self.state._player_stand_locked(self.turn_user_id)
            if embed and self.state.message:
                try:
                    kwargs = {"embed": embed, "view": next_view}
                    if png_file:
                        kwargs["attachments"] = [png_file]
                    await self.state.message.edit(**kwargs)
                except Exception:
                    pass


class BlackjackPvPLobbyView(discord.ui.View):
    def __init__(self, bot, host: discord.User, bet: int, channel_id: int, max_players: int = MAX_PVP_PLAYERS):
        super().__init__(timeout=GAME_TIMEOUT_SEC)
        self.bot = bot
        self.host = host
        self.bet = bet
        self.channel_id = channel_id
        self.max_players = max(2, min(max_players, MAX_PVP_PLAYERS))
        self.players = [host]
        self.lock = asyncio.Lock()
        self.started_or_closed = False
        self.message = None

    def build_lobby_embed(self):
        n = len(self.players)
        ds = "\n".join([
            f"• {p.mention} {'👑 *(Chủ bàn)*' if p.id == self.host.id else '✅'}"
            for p in self.players
        ])
        embed = discord.Embed(
            title="🎰 SẢNH BLACKJACK CASINO (CÙNG ĐẤU NHÀ CÁI) 🎰",
            description=(
                f"💰 **Mức cược mỗi người:** `{self.bet:,} 🪙`\n"
                f"🤖 **Thể thức:** Mỗi người chơi **cược riêng theo bài Nhà Cái (Dealer)** như ngoài casino\n\n"
                f"👥 **Người chơi đã ngồi vào bàn ({n}/{self.max_players}):**\n{ds}\n\n"
                f"*(Bấm **Tham Gia Cược** để ngồi vào bàn, tối đa {self.max_players} người)*"
            ),
            color=discord.Color.blurple()
        )
        embed.set_footer(text=f"Chủ bàn bấm Bắt Đầu khi có từ 2 người trở lên • Cooldown sảnh {int(GAME_TIMEOUT_SEC)}s")
        return embed

    @discord.ui.button(label="✋ Tham Gia Cược", style=discord.ButtonStyle.primary)
    async def btn_join(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with self.lock:
            if self.started_or_closed:
                await interaction.response.send_message("❌ Sảnh này đã đóng hoặc trận đấu đã bắt đầu!", ephemeral=True, delete_after=3.0)
                return

            uid = interaction.user.id
            if any(p.id == uid for p in self.players):
                await interaction.response.send_message("❌ Bạn đã ở trong bàn này rồi!", ephemeral=True, delete_after=3.0)
                return

            if len(self.players) >= self.max_players:
                await interaction.response.send_message("❌ Bàn đã đủ số người tối đa!", ephemeral=True, delete_after=3.0)
                return

            if uid in active_bj_games:
                await interaction.response.send_message("⚠️ Bạn đang kẹt ở một ván Blackjack khác!", ephemeral=True, delete_after=3.0)
                return

            info = ensure_user(uid)
            if info["balance"] < self.bet:
                await interaction.response.send_message(
                    f"❌ Bạn không đủ **{self.bet:,} 🪙** để tham gia! (Hiện có: **{info['balance']:,} 🪙**)",
                    ephemeral=True,
                    delete_after=4.0
                )
                return

            update_balance(uid, -self.bet)
            active_bj_games.add(uid)
            self.players.append(interaction.user)

            await interaction.response.edit_message(embed=self.build_lobby_embed(), view=self)

    @discord.ui.button(label="▶️ Bắt Đầu", style=discord.ButtonStyle.success)
    async def btn_start(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with self.lock:
            if interaction.user.id != self.host.id:
                await interaction.response.send_message("❌ Chỉ chủ phòng mới được bắt đầu trận đấu!", ephemeral=True, delete_after=3.0)
                return

            if self.started_or_closed:
                await interaction.response.defer()
                return

            if len(self.players) < 2:
                await interaction.response.send_message("❌ Cần ít nhất **2 người** để mở bàn Casino!", ephemeral=True, delete_after=3.0)
                return

            self.started_or_closed = True
            self.stop()
            await interaction.response.defer()

            state_obj = PvPGameState(self.bot, self.players, self.bet, self.channel_id)
            for p in self.players:
                user_active_views[p.id] = state_obj

            embed, png_file, turn_view = state_obj.start_match()
            kwargs = {"embed": embed, "view": turn_view}
            if png_file:
                kwargs["attachments"] = [png_file]
            msg = await interaction.edit_original_response(**kwargs)
            state_obj.message = msg

    @discord.ui.button(label="❌ Hủy Phòng", style=discord.ButtonStyle.danger)
    async def btn_cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with self.lock:
            if interaction.user.id != self.host.id:
                await interaction.response.send_message("❌ Chỉ chủ phòng mới được hủy!", ephemeral=True, delete_after=3.0)
                return

            if self.started_or_closed:
                await interaction.response.defer()
                return

            self.started_or_closed = True
            self.stop()
            for p in self.players:
                update_balance(p.id, self.bet)
                active_bj_games.discard(p.id)

            embed = discord.Embed(
                title="🛑 SẢNH BLACKJACK CASINO ĐÃ HỦY",
                description=f"Chủ bàn {self.host.mention} đã hủy bàn. Toàn bộ tiền cược đã được hoàn lại.",
                color=discord.Color.dark_grey()
            )
            await interaction.response.edit_message(embed=embed, view=None)

    async def on_timeout(self):
        async with self.lock:
            if self.started_or_closed:
                return
            self.started_or_closed = True
            for p in self.players:
                update_balance(p.id, self.bet)
                active_bj_games.discard(p.id)

            if self.message:
                try:
                    embed = discord.Embed(
                        title=f"⌛ SẢNH BLACKJACK CASINO HẾT HẠN ({int(GAME_TIMEOUT_SEC)}s)",
                        description="Không đủ người hoặc quá thời gian chờ. Tiền cược đã được hoàn lại cho mọi người.",
                        color=discord.Color.dark_grey()
                    )
                    await self.message.edit(embed=embed, view=None)
                except Exception:
                    pass


# ==========================================
# KHỞI TẠO SLASH COMMANDS & PREFIX COMMANDS
# ==========================================
def setup_blackjack(bot):
    @bot.listen("on_ready")
    async def bj_on_ready():
        await init_sqlite(bot)
        if not auto_backup_bj_loop.is_running():
            auto_backup_bj_loop.start()
            print("✅ Vòng lặp Backup Blackjack Economy đã khởi động!", flush=True)

    @tasks.loop(seconds=45)
    async def auto_backup_bj_loop():
        if DB_LOADED and DB_DIRTY:
            await backup_sqlite_to_cloud(bot)

    @bot.listen("on_message")
    async def bj_chat_listener(message: discord.Message):
        if message.author.bot or not message.guild:
            return

        game_obj = user_active_views.get(message.author.id)
        if not game_obj or game_obj.finished or game_obj.channel_id != message.channel.id:
            return

        cmd = message.content.strip().lower()
        if isinstance(game_obj, BlackjackView):
            await game_obj.handle_chat_command(cmd)
        elif isinstance(game_obj, PvPGameState):
            await game_obj.handle_chat_command(cmd, message.author.id)

    async def start_blackjack_game(user: discord.User, channel_id: int, bet_str: str, send_func, is_ephemeral_err=False):
        if not DB_LOADED:
            await init_sqlite(bot)

        if user.id in active_bj_games:
            err_msg = "⚠️ Bạn đang có một ván Blackjack chưa hoàn thành! Hãy chơi xong ván cũ trước."
            if is_ephemeral_err:
                await send_func(err_msg, ephemeral=True)
            else:
                await send_func(err_msg)
            return

        info = ensure_user(user.id)
        bet, err = parse_bet(bet_str, info["balance"])
        if err:
            if is_ephemeral_err:
                await send_func(err, ephemeral=True)
            else:
                await send_func(err)
            return

        active_bj_games.add(user.id)
        bet_deducted = False
        view = None
        try:
            update_balance(user.id, -bet)
            bet_deducted = True
            view = BlackjackView(bot, user, bet, channel_id)
            embed, png_file, instant_end = view.build_initial_turn()

            if instant_end:
                msg = await send_func(embed=embed, view=None, file=png_file)
                view.message = msg
            else:
                user_active_views[user.id] = view
                msg = await send_func(embed=embed, view=view, file=png_file)
                view.message = msg
        except Exception as e:
            active_bj_games.discard(user.id)
            user_active_views.pop(user.id, None)
            if bet_deducted and not (view and view.finished):
                update_balance(user.id, bet)
            print(f"[BJ] Lỗi khởi tạo ván: {e}", flush=True)

    async def start_pvp_lobby(user: discord.User, channel_id: int, bet_str: str, max_players: int, send_func, is_ephemeral_err=False):
        if not DB_LOADED:
            await init_sqlite(bot)

        if user.id in active_bj_games:
            err_msg = "⚠️ Bạn đang có một ván hoặc sảnh Blackjack chưa hoàn thành!"
            if is_ephemeral_err:
                await send_func(err_msg, ephemeral=True)
            else:
                await send_func(err_msg)
            return

        info = ensure_user(user.id)
        bet, err = parse_bet(bet_str, info["balance"])
        if err:
            if is_ephemeral_err:
                await send_func(err, ephemeral=True)
            else:
                await send_func(err)
            return

        active_bj_games.add(user.id)
        try:
            update_balance(user.id, -bet)
            lobby = BlackjackPvPLobbyView(bot, user, bet, channel_id, max_players=max_players)
            msg = await send_func(embed=lobby.build_lobby_embed(), view=lobby)
            lobby.message = msg
        except Exception as e:
            active_bj_games.discard(user.id)
            update_balance(user.id, bet)
            print(f"[BJ_PVP] Lỗi tạo sảnh solo: {e}", flush=True)

    # 1. LỆNH CHƠI BLACKJACK VỚI NHÀ CÁI (/blackjack và !bj)
    @bot.tree.command(name="blackjack", description="Chơi Blackjack (Xì Dách) với Nhà Cái")
    @app_commands.describe(tien_cuoc="Số tiền cược (VD: 500, 10k, half, all)")
    async def slash_blackjack(interaction: discord.Interaction, tien_cuoc: str):
        async def sender(content=None, *, embed=None, view=None, file=None, ephemeral=False):
            if ephemeral:
                await interaction.response.send_message(content=content, embed=embed, ephemeral=True)
                return None
            kwargs = {"content": content, "embed": embed}
            if view is not None:
                kwargs["view"] = view
            if file is not None:
                kwargs["file"] = file
            await interaction.response.send_message(**kwargs)
            return await interaction.original_response()

        await start_blackjack_game(interaction.user, interaction.channel.id, tien_cuoc, sender, is_ephemeral_err=True)

    @bot.command(name="bj", aliases=["blackjack"])
    async def prefix_blackjack(ctx: commands.Context, tien_cuoc: str = "100"):
        async def sender(content=None, *, embed=None, view=None, file=None):
            kwargs = {"content": content, "embed": embed}
            if view is not None:
                kwargs["view"] = view
            if file is not None:
                kwargs["file"] = file
            return await ctx.send(**kwargs)

        await start_blackjack_game(ctx.author, ctx.channel.id, tien_cuoc, sender, is_ephemeral_err=False)

    # 2. LỆNH MỞ BÀN BLACKJACK CASINO NHIỀU NGƯỜI CƯỢC THEO DEALER (/bjsolo và !bjsolo)
    @bot.tree.command(name="bjsolo", description="Tạo bàn Blackjack Casino (2-5 người) cùng cược theo bài Nhà Cái")
    @app_commands.describe(
        tien_cuoc="Số tiền cược mỗi người (VD: 500, 10k, half, all)",
        so_nguoi="Số người tối đa trong bàn (từ 2 đến 5 người, mặc định 5)"
    )
    async def slash_bjsolo(interaction: discord.Interaction, tien_cuoc: str, so_nguoi: int = 5):
        async def sender(content=None, *, embed=None, view=None, ephemeral=False):
            if ephemeral:
                await interaction.response.send_message(content=content, embed=embed, ephemeral=True)
                return None
            await interaction.response.send_message(content=content, embed=embed, view=view)
            return await interaction.original_response()

        await start_pvp_lobby(interaction.user, interaction.channel.id, tien_cuoc, so_nguoi, sender, is_ephemeral_err=True)

    @bot.command(name="bjsolo", aliases=["bjpvp", "bjban"])
    async def prefix_bjsolo(ctx: commands.Context, tien_cuoc: str = "100", so_nguoi: int = 5):
        async def sender(content=None, *, embed=None, view=None):
            return await ctx.send(content=content, embed=embed, view=view)

        await start_pvp_lobby(ctx.author, ctx.channel.id, tien_cuoc, so_nguoi, sender, is_ephemeral_err=False)

    # 3. LỆNH ĐIỂM DANH NHẬN TIỀN HẰNG NGÀY (/daily)
    @bot.tree.command(name="daily", description="Nhận thưởng xu hằng ngày để chơi Blackjack")
    async def slash_daily(interaction: discord.Interaction):
        if not DB_LOADED:
            await init_sqlite(bot)

        info = ensure_user(interaction.user.id)
        now = time.time()
        cooldown = 86400
        elapsed = now - info["last_daily"]

        if elapsed < cooldown:
            rem = int(cooldown - elapsed)
            h, rem = divmod(rem, 3600)
            m, s = divmod(rem, 60)
            await interaction.response.send_message(
                f"⏳ Bạn đã nhận thưởng hôm nay rồi! Quay lại sau **{h} giờ {m} phút {s} giây**.",
                ephemeral=True
            )
            return

        new_streak = info["streak"] + 1 if elapsed < (cooldown * 2) else 1
        bonus = min(new_streak * 200, 3000)
        total_gain = DAILY_REWARD + bonus
        new_bal = info["balance"] + total_gain

        cursor.execute(
            "UPDATE users SET balance = ?, last_daily = ?, streak = ? WHERE user_id = ?",
            (new_bal, now, new_streak, str(interaction.user.id))
        )
        conn.commit()
        await backup_sqlite_to_cloud(bot)

        embed = discord.Embed(title="🎁 ĐIỂM DANH HẰNG NGÀY", color=discord.Color.green())
        embed.description = (
            f"💰 Bạn nhận được **{total_gain:,} 🪙** (`{DAILY_REWARD:,}` cơ bản + `{bonus:,}` thưởng chuỗi)\n"
            f"🔥 Chuỗi điểm danh: **{new_streak} ngày**\n"
            f"🏦 Số dư hiện tại: **{new_bal:,} 🪙**"
        )
        await interaction.response.send_message(embed=embed)

    # 4. LỆNH XEM SỐ DƯ (/cash)
    @bot.tree.command(name="cash", description="Kiểm tra số dư xu Blackjack hiện tại")
    @app_commands.describe(member="Người muốn kiểm tra (để trống để xem của bạn)")
    async def slash_cash(interaction: discord.Interaction, member: discord.Member = None):
        if not DB_LOADED:
            await init_sqlite(bot)

        target = member or interaction.user
        info = ensure_user(target.id)
        embed = discord.Embed(
            title=f"💰 VÍ TIỀN CỦA {target.display_name.upper()}",
            description=(
                f"• Số dư hiện có: **{info['balance']:,} 🪙**\n"
                f"• Thành tích Blackjack: **{info['wins']} Thắng** / **{info['losses']} Thua**"
            ),
            color=discord.Color.gold()
        )
        embed.set_thumbnail(url=target.display_avatar.url)
        await interaction.response.send_message(embed=embed)

    # 5. LỆNH CHUYỂN TIỀN (/give)
    @bot.tree.command(name="give", description="Chuyển xu cho thành viên khác")
    @app_commands.describe(member="Người nhận", so_tien="Số xu muốn chuyển")
    async def slash_give(interaction: discord.Interaction, member: discord.Member, so_tien: int):
        if not DB_LOADED:
            await init_sqlite(bot)

        if member.bot or member.id == interaction.user.id:
            await interaction.response.send_message("❌ Không thể tự chuyển cho bản thân hoặc Bot!", ephemeral=True)
            return

        if so_tien <= 0:
            await interaction.response.send_message("❌ Số tiền chuyển phải lớn hơn 0!", ephemeral=True)
            return

        sender_info = ensure_user(interaction.user.id)
        if sender_info["balance"] < so_tien:
            await interaction.response.send_message(
                f"❌ Bạn không đủ tiền! Số dư hiện tại: **{sender_info['balance']:,} 🪙**.",
                ephemeral=True
            )
            return

        update_balance(interaction.user.id, -so_tien)
        update_balance(member.id, so_tien)
        await backup_sqlite_to_cloud(bot)

        await interaction.response.send_message(
            f"💸 {interaction.user.mention} đã chuyển **{so_tien:,} 🪙** cho {member.mention}!"
        )

    # 6. LỆNH CỘNG TIỀN ĐẶC QUYỀN (/addcash và !addcash)
    @bot.tree.command(name="addcash", description="Cộng xu Blackjack cho thành viên (Quyền đặc biệt)")
    @app_commands.describe(member="Người nhận xu", so_tien="Số xu muốn cộng")
    async def slash_addcash(interaction: discord.Interaction, member: discord.Member, so_tien: int):
        if not is_money_admin(interaction.user.id):
            await interaction.response.send_message("❌ Bạn không có quyền sử dụng lệnh này!", ephemeral=True)
            return

        if not DB_LOADED:
            await init_sqlite(bot)

        if member.bot:
            await interaction.response.send_message("❌ Không thể cộng tiền cho Bot!", ephemeral=True)
            return

        if so_tien <= 0:
            await interaction.response.send_message("❌ Số tiền cộng phải lớn hơn `0`!", ephemeral=True)
            return

        new_bal = update_balance(member.id, so_tien)
        await backup_sqlite_to_cloud(bot)

        embed = discord.Embed(
            title="💳 CẤP VỐN THÀNH CÔNG",
            description=(
                f"• Người nhận: {member.mention}\n"
                f"• Số tiền cộng: **+{so_tien:,} 🪙**\n"
                f"• Số dư mới: **{new_bal:,} 🪙**"
            ),
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed)

    @bot.command(name="addcash")
    async def prefix_addcash(ctx: commands.Context, member: discord.Member, so_tien: int):
        if not is_money_admin(ctx.author.id):
            return

        if not DB_LOADED:
            await init_sqlite(bot)

        if member.bot or so_tien <= 0:
            await ctx.send("❌ Mục tiêu hoặc số tiền không hợp lệ!")
            return

        new_bal = update_balance(member.id, so_tien)
        await backup_sqlite_to_cloud(bot)
        await ctx.send(f"💳 Đã cộng **+{so_tien:,} 🪙** cho {member.mention} (Số dư mới: **{new_bal:,} 🪙**).")

    # 7. BẢNG XẾP HẠNG ĐẠI GIA (/top)
    @bot.tree.command(name="top", description="Xem bảng xếp hạng Top 10 đại gia Blackjack")
    async def slash_top(interaction: discord.Interaction):
        if not DB_LOADED:
            await init_sqlite(bot)

        cursor.execute("SELECT user_id, balance, wins, losses FROM users ORDER BY balance DESC LIMIT 10")
        rows = cursor.fetchall()

        if not rows:
            await interaction.response.send_message("📭 Chưa có dữ liệu người chơi nào!", ephemeral=True)
            return

        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for idx, (uid, bal, wins, losses) in enumerate(rows):
            prefix = medals[idx] if idx < 3 else f"`#{idx + 1}`"
            lines.append(f"{prefix} <@{uid}> — **{bal:,} 🪙** *(W: {wins} / L: {losses})*")

        embed = discord.Embed(
            title="🏆 BẢNG XẾP HẠNG ĐẠI GIA BLACKJACK 🏆",
            description="\n".join(lines),
            color=discord.Color.gold()
        )
        await interaction.response.send_message(embed=embed)