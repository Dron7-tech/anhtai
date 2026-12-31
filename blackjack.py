import discord
from discord.ext import commands, tasks
from discord import app_commands
import sqlite3
import random
import asyncio
import time

# ==========================================
# CẤU HÌNH HỆ THỐNG BLACKJACK (CHUẨN OWO)
# ==========================================
DB_FILE = "blackjack_economy.db"
CHANNEL_NHA_TU = 1552432404730486864  # Dùng chung guild để tìm kênh database-nhatu
MONEY_ADMIN_IDS = [489462098896617513]  # Danh sách ID có quyền cộng tiền
MAX_BET = 250_000                     # Giới hạn cược tối đa mỗi ván giống OwO
DAILY_REWARD = 1_000                  # Thưởng điểm danh mỗi ngày
START_BALANCE = 2_000                 # Vốn khởi nghiệp cho người chơi mới

SUITS = ["♠️", "♥️", "♦️", "♣️"]
RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]

conn = None
cursor = None
DB_CHANNEL_ID = None
DB_LOADED = False
DB_DIRTY = False

# Chống mở 2 ván cùng lúc để tránh bug nhân đôi tiền
active_bj_games = set()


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
def tao_bo_bai():
    deck = [(rank, suit) for suit in SUITS for rank in RANKS]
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


def format_hand(hand, hide_second=False):
    if hide_second and len(hand) >= 2:
        r1, s1 = hand[0]
        return f"`{s1}{r1}`  `🂠`"
    return "  ".join([f"`{suit}{rank}`" for rank, suit in hand])


def format_score(total, is_soft):
    return f"{total}*" if is_soft else f"{total}"


def parse_bet(bet_input: str, current_balance: int):
    s = bet_input.strip().lower().replace(",", "").replace(".", "")
    if s in ["all", "allin", "max"]:
        if current_balance <= 0:
            return None, "❌ Bạn đã cháy túi (`0 🪙`)! Dùng `/daily` để nhận trợ cấp."
        return min(current_balance, MAX_BET), None

    try:
        if s.endswith("k"):
            val = int(float(s[:-1]) * 1000)
        else:
            val = int(s)
    except ValueError:
        return None, "❌ Số tiền cược không hợp lệ! Nhập số (VD: `500`, `10k`) hoặc `all`."

    if val <= 0:
        return None, "❌ Tiền cược phải lớn hơn `0`!"
    if val > MAX_BET:
        return None, f"❌ Mức cược tối đa mỗi ván là **{MAX_BET:,} 🪙**!"
    if val > current_balance:
        return None, f"❌ Bạn không đủ tiền! Số dư hiện tại: **{current_balance:,} 🪙**."

    return val, None


# ==========================================
# CLASS ĐIỀU KHIỂN VÁN BLACKJACK
# ==========================================
class BlackjackView(discord.ui.View):
    def __init__(self, bot, user: discord.User, bet: int, channel_id: int):
        super().__init__(timeout=60.0)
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

    def build_embed(self, state="playing", status_text="", color=discord.Color.gold()):
        p_total, p_soft = tinh_diem(self.player_hand)
        d_total, d_soft = tinh_diem(self.dealer_hand)

        embed = discord.Embed(color=color)
        embed.set_author(
            name=f"{self.user.display_name} đã đặt cược {self.bet:,} 🪙 chơi Blackjack",
            icon_url=self.user.display_avatar.url
        )

        p_str = format_hand(self.player_hand)
        p_label = f"👤 Bài của bạn [{format_score(p_total, p_soft)}]"

        if state == "playing":
            d_first_val, d_first_soft = tinh_diem([self.dealer_hand[0]])
            d_str = format_hand(self.dealer_hand, hide_second=True)
            d_label = f"🤖 Nhà Cái [{format_score(d_first_val, d_first_soft)} + ?]"
        else:
            d_str = format_hand(self.dealer_hand, hide_second=False)
            d_label = f"🤖 Nhà Cái [{format_score(d_total, d_soft)}]"

        embed.add_field(name=p_label, value=p_str, inline=True)
        embed.add_field(name=d_label, value=d_str, inline=True)

        if status_text:
            embed.description = status_text

        if state == "playing":
            embed.set_footer(text="Bấm nút bên dưới hoặc gõ hit / stand • Tự động xử thua sau 60s")
        else:
            bal = ensure_user(self.user.id)["balance"]
            embed.set_footer(text=f"Số dư hiện tại: {bal:,} 🪙")

        return embed

    def finish_cleanup(self):
        self.finished = True
        for item in self.children:
            item.disabled = True
        active_bj_games.discard(self.user.id)
        self.stop()

    async def check_initial_blackjack(self):
        p_total, _ = tinh_diem(self.player_hand)
        d_total, _ = tinh_diem(self.dealer_hand)

        if p_total == 21 or d_total == 21:
            self.finish_cleanup()
            if p_total == 21 and d_total == 21:
                update_balance(self.user.id, self.bet)
                return self.build_embed(
                    state="ended",
                    status_text=f"🤝 **CẢ HAI CÙNG BLACKJACK!** Hòa tiền, hoàn lại **{self.bet:,} 🪙**.",
                    color=discord.Color.light_grey()
                ), True
            elif p_total == 21:
                payout = self.bet * 2
                update_balance(self.user.id, payout, win_delta=1)
                return self.build_embed(
                    state="ended",
                    status_text=f"🎉 **BLACKJACK!** Bạn thắng ngay lập tức và nhận **{payout:,} 🪙** (`+{self.bet:,} 🪙`)!",
                    color=discord.Color.green()
                ), True
            else:
                update_balance(self.user.id, 0, loss_delta=1)
                return self.build_embed(
                    state="ended",
                    status_text=f"💀 **NHÀ CÁI CÓ BLACKJACK!** Bạn thua và mất **{self.bet:,} 🪙**.",
                    color=discord.Color.red()
                ), True

        return self.build_embed(
            state="playing",
            status_text="Chọn **Rút bài (Hit)** hoặc **Dằn bài (Stand)** để tiếp tục.",
            color=discord.Color.gold()
        ), False

    async def do_hit(self):
        async with self.lock:
            if self.finished:
                return None

            self.player_hand.append(self.deck.pop())
            p_total, _ = tinh_diem(self.player_hand)

            if p_total > 21:
                self.finish_cleanup()
                update_balance(self.user.id, 0, loss_delta=1)
                return self.build_embed(
                    state="ended",
                    status_text=f"💥 **QUẮC ({p_total} điểm)!** Bạn đã thua và mất **{self.bet:,} 🪙**.",
                    color=discord.Color.red()
                )

            if p_total == 21:
                return await self._resolve_dealer_locked()

            return self.build_embed(
                state="playing",
                status_text="Bạn vừa rút thêm 1 lá. Chọn **Rút bài** hoặc **Dằn bài**.",
                color=discord.Color.gold()
            )

    async def do_stand(self):
        async with self.lock:
            if self.finished:
                return None
            return await self._resolve_dealer_locked()

    async def _resolve_dealer_locked(self):
        self.finish_cleanup()
        p_total, _ = tinh_diem(self.player_hand)
        d_total, _ = tinh_diem(self.dealer_hand)

        while d_total < 17:
            self.dealer_hand.append(self.deck.pop())
            d_total, _ = tinh_diem(self.dealer_hand)

        if d_total > 21:
            payout = self.bet * 2
            update_balance(self.user.id, payout, win_delta=1)
            return self.build_embed(
                state="ended",
                status_text=f"🎉 **NHÀ CÁI QUẮC ({d_total} điểm)!** Bạn thắng **{payout:,} 🪙** (`+{self.bet:,} 🪙`)!",
                color=discord.Color.green()
            )
        elif p_total > d_total:
            payout = self.bet * 2
            update_balance(self.user.id, payout, win_delta=1)
            return self.build_embed(
                state="ended",
                status_text=f"🏆 **BẠN THẮNG ({p_total} vs {d_total})!** Nhận được **{payout:,} 🪙** (`+{self.bet:,} 🪙`)!",
                color=discord.Color.green()
            )
        elif p_total < d_total:
            update_balance(self.user.id, 0, loss_delta=1)
            return self.build_embed(
                state="ended",
                status_text=f"💀 **BẠN THUA ({p_total} vs {d_total})!** Mất **{self.bet:,} 🪙**.",
                color=discord.Color.red()
            )
        else:
            update_balance(self.user.id, self.bet)
            return self.build_embed(
                state="ended",
                status_text=f"🤝 **HÒA ({p_total} vs {d_total})!** Hoàn lại **{self.bet:,} 🪙**.",
                color=discord.Color.light_grey()
            )

    @discord.ui.button(label="👊 Rút bài (Hit)", style=discord.ButtonStyle.primary)
    async def btn_hit(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Đây không phải bàn chơi của bạn!", ephemeral=True, delete_after=3.0)
            return

        await interaction.response.defer()
        embed = await self.do_hit()
        if embed:
            await interaction.edit_original_response(embed=embed, view=None if self.finished else self)

    @discord.ui.button(label="🛑 Dằn bài (Stand)", style=discord.ButtonStyle.secondary)
    async def btn_stand(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user.id:
            await interaction.response.send_message("❌ Đây không phải bàn chơi của bạn!", ephemeral=True, delete_after=3.0)
            return

        await interaction.response.defer()
        embed = await self.do_stand()
        if embed:
            await interaction.edit_original_response(embed=embed, view=None)

    async def on_timeout(self):
        async with self.lock:
            if self.finished:
                return
            self.finish_cleanup()
            update_balance(self.user.id, 0, loss_delta=1)
            if self.message:
                try:
                    embed = self.build_embed(
                        state="ended",
                        status_text=f"⌛ **HẾT THỜI GIAN!** Bạn bỏ bàn và mất **{self.bet:,} 🪙**.",
                        color=discord.Color.dark_grey()
                    )
                    await self.message.edit(embed=embed, view=None)
                except Exception:
                    pass


user_active_views = {}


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

        view = user_active_views.get(message.author.id)
        if not view or view.finished or view.channel_id != message.channel.id:
            return

        cmd = message.content.strip().lower()
        if cmd in ["hit", "h", "rut", "rút"]:
            embed = await view.do_hit()
            if embed and view.message:
                try:
                    await view.message.edit(embed=embed, view=None if view.finished else view)
                except Exception:
                    pass
                if view.finished:
                    user_active_views.pop(message.author.id, None)
        elif cmd in ["stand", "s", "dan", "dằn"]:
            embed = await view.do_stand()
            if embed and view.message:
                try:
                    await view.message.edit(embed=embed, view=None)
                except Exception:
                    pass
                user_active_views.pop(message.author.id, None)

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
        try:
            update_balance(user.id, -bet)
            view = BlackjackView(bot, user, bet, channel_id)
            embed, instant_end = await view.check_initial_blackjack()

            if instant_end:
                await send_func(embed=embed, view=None)
            else:
                user_active_views[user.id] = view
                msg = await send_func(embed=embed, view=view)
                view.message = msg
        except Exception as e:
            active_bj_games.discard(user.id)
            user_active_views.pop(user.id, None)
            print(f"[BJ] Lỗi khởi tạo ván: {e}", flush=True)

    # 1. LỆNH CHƠI BLACKJACK (/blackjack và !bj)
    @bot.tree.command(name="blackjack", description="Chơi Blackjack (Xì Dách) kiểu OwO Bot")
    @app_commands.describe(tien_cuoc="Số tiền cược (VD: 500, 10k, all)")
    async def slash_blackjack(interaction: discord.Interaction, tien_cuoc: str):
        async def sender(content=None, *, embed=None, view=None, ephemeral=False):
            if ephemeral:
                await interaction.response.send_message(content=content, embed=embed, ephemeral=True)
                return None
            if view is None:
                await interaction.response.send_message(content=content, embed=embed)
            else:
                await interaction.response.send_message(content=content, embed=embed, view=view)
            return await interaction.original_response()

        await start_blackjack_game(interaction.user, interaction.channel.id, tien_cuoc, sender, is_ephemeral_err=True)

    @bot.command(name="bj", aliases=["blackjack"])
    async def prefix_blackjack(ctx: commands.Context, tien_cuoc: str = "100"):
        async def sender(content=None, *, embed=None, view=None):
            return await ctx.send(content=content, embed=embed, view=view)

        await start_blackjack_game(ctx.author, ctx.channel.id, tien_cuoc, sender, is_ephemeral_err=False)

    # 2. LỆNH ĐIỂM DANH NHẬN TIỀN HẰNG NGÀY (/daily)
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

    # 3. LỆNH XEM SỐ DƯ (/cash)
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

    # 4. LỆNH CHUYỂN TIỀN (/give)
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

    # 5. LỆNH CỘNG TIỀN ĐẶC QUYỀN (/addcash và !addcash)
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

    # 6. BẢNG XẾP HẠNG ĐẠI GIA (/top)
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