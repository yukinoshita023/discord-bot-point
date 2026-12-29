import random
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from google.cloud import firestore as gcf
from firebase_config import db

WAKUSEI_KEY = "わくせい"
MAX_SELECT_OPTIONS = 25  # Discordのセレクトメニューの選択肢の上限

_rng = random.SystemRandom()


@gcf.transactional
def _try_deduct(tx, ref, amount: int) -> bool:
    snap = ref.get(transaction=tx)
    cur = int((snap.to_dict() or {}).get("points", {}).get(WAKUSEI_KEY, 0)) if snap.exists else 0
    if cur < amount:
        return False
    tx.set(ref, {"points": {WAKUSEI_KEY: cur - amount}}, merge=True)
    return True


@gcf.transactional
def _add_points(tx, ref, amount: int) -> int:
    snap = ref.get(transaction=tx)
    cur = int((snap.to_dict() or {}).get("points", {}).get(WAKUSEI_KEY, 0)) if snap.exists else 0
    new_val = cur + amount
    tx.set(ref, {"points": {WAKUSEI_KEY: new_val}}, merge=True)
    return new_val


def _refund_all(participants, amount: int):
    for user_id in participants:
        ref = db.collection("users").document(str(user_id))
        _add_points(db.transaction(), ref, amount)


def _split_pot(pot: int, winner_ids: list[int]) -> dict[int, int]:
    """掛け金の合計を勝者で山分けする。割り切れない端数は1wpずつランダムな勝者に配る。"""
    share, remainder = divmod(pot, len(winner_ids))
    payouts = {uid: share for uid in winner_ids}
    for uid in _rng.sample(winner_ids, remainder):
        payouts[uid] += 1
    return payouts


class GambleView(discord.ui.View):
    def __init__(self, host: discord.Member, amount: int, voice_channel_id: int, title: Optional[str] = None):
        super().__init__(timeout=3600)  # 1時間
        self.host = host
        self.amount = amount
        self.voice_channel_id = voice_channel_id
        self.title = title.strip() if title and title.strip() else "賭博会"
        self.participants: dict[int, discord.Member] = {}
        self.confirmed = False
        self.pot = 0
        self.message: discord.Message | None = None

        self.join_button = JoinButton()
        self.confirm_button = ConfirmButton()
        self.add_item(self.join_button)
        self.add_item(self.confirm_button)

    def build_embed(self) -> discord.Embed:
        names = "\n".join(m.display_name for m in self.participants.values()) or "（まだいません）"
        return discord.Embed(
            title=f"🎲 {self.title}",
            description=(
                f"主催者：{self.host.display_name}\n"
                f"掛け金：**{self.amount:,}** wp / 人\n"
                f"受付時間：**1時間**\n\n"
                f"**参加者（{len(self.participants)}人）**\n{names}"
            ),
            color=discord.Color.gold(),
        )

    async def on_timeout(self):
        if self.confirmed:
            return
        self.join_button.disabled = True
        self.confirm_button.disabled = True
        if self.message:
            try:
                await self.message.edit(content="⏰ タイムアウトしたため終了しました。", view=self)
            except discord.HTTPException:
                pass


class JoinButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="参加する", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        view: GambleView = self.view
        member = interaction.user
        if not isinstance(member, discord.Member):
            return await interaction.response.send_message("エラーが発生しました。", ephemeral=True)

        if view.confirmed:
            return await interaction.response.send_message("すでに確定済みです。", ephemeral=True)

        voice_state = member.voice
        if voice_state is None or voice_state.channel is None or voice_state.channel.id != view.voice_channel_id:
            return await interaction.response.send_message("主催者と同じ通話部屋にいる人だけ参加できます。", ephemeral=True)

        if member.id in view.participants:
            view.participants.pop(member.id)
        else:
            view.participants[member.id] = member

        await interaction.response.edit_message(embed=view.build_embed(), view=view)


class ConfirmButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="確定する", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction):
        view: GambleView = self.view

        if interaction.user.id != view.host.id:
            return await interaction.response.send_message("主催者だけが確定できます。", ephemeral=True)

        if view.confirmed:
            return await interaction.response.send_message("すでに確定済みです。", ephemeral=True)

        if len(view.participants) < 2:
            return await interaction.response.send_message("参加者が2人以上集まってから確定してください。", ephemeral=True)

        if len(view.participants) > MAX_SELECT_OPTIONS:
            return await interaction.response.send_message(
                f"参加者は {MAX_SELECT_OPTIONS} 人までです。人数を減らしてから確定してください。", ephemeral=True
            )

        view.confirmed = True

        insufficient = []
        for user_id, member in list(view.participants.items()):
            ref = db.collection("users").document(str(user_id))
            ok = _try_deduct(db.transaction(), ref, view.amount)
            if not ok:
                insufficient.append(member)
                view.participants.pop(user_id)

        if insufficient:
            names = "、".join(m.display_name for m in insufficient)
            await interaction.channel.send(f"⚠️ {names} は残高不足のため賭けから除外されました。")

        if len(view.participants) < 2:
            # 集まった掛け金は徴収済みの参加者へ返金して中止
            _refund_all(view.participants, view.amount)

            view.join_button.disabled = True
            view.confirm_button.disabled = True
            view.stop()
            return await interaction.response.edit_message(
                content="参加者が不足したため賭博は中止されました（徴収済みの掛け金は返金しました）。",
                embed=view.build_embed(),
                view=view,
            )

        view.pot = view.amount * len(view.participants)
        view.join_button.disabled = True
        view.confirm_button.disabled = True
        view.stop()

        select_view = WinnerSelectView(view)
        await interaction.response.edit_message(
            content=f"💰 掛け金を徴収しました。合計 **{view.pot:,}** wp。主催者は勝者を選んでください（複数選ぶとチーム戦になります）。",
            embed=view.build_embed(),
            view=select_view,
        )
        select_view.message = await interaction.original_response()


class WinnerSelectView(discord.ui.View):
    """勝者を1人以上選んで確定する。複数選ぶとチーム戦として掛け金を山分けする。"""

    def __init__(self, gamble: GambleView):
        super().__init__(timeout=600)  # 10分
        self.gamble = gamble
        self.resolved = False
        self.selected: list[int] = []
        self.message: discord.Message | None = None

        self.winner_select = WinnerSelect(self)
        self.resolve_button = ResolveButton()
        self.void_button = VoidButton()
        self.add_item(self.winner_select)
        self.add_item(self.resolve_button)
        self.add_item(self.void_button)

    def selection_text(self) -> str:
        if not self.selected:
            return "主催者は勝者を選んでください（複数選ぶとチーム戦になります）。"
        names = "、".join(self.gamble.participants[uid].display_name for uid in self.selected)
        return f"選択中の勝者：**{names}**\nよければ「結果を確定する」を押してください。"

    def finish(self):
        self.resolved = True
        for item in self.children:
            item.disabled = True
        self.stop()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.gamble.host.id:
            await interaction.response.send_message("主催者だけが操作できます。", ephemeral=True)
            return False
        if self.resolved:
            await interaction.response.send_message("すでに結果が確定しています。", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.resolved:
            return
        # 勝者未確定のままタイムアウトした場合は全員に返金
        self.finish()
        _refund_all(self.gamble.participants, self.gamble.amount)

        if self.message:
            try:
                await self.message.edit(
                    content="⏰ 勝者が確定されないままタイムアウトしたため、掛け金を全員に返金しました。",
                    view=self,
                )
            except discord.HTTPException:
                pass


class WinnerSelect(discord.ui.Select):
    def __init__(self, parent_view: WinnerSelectView):
        participants = parent_view.gamble.participants
        options = [
            discord.SelectOption(label=member.display_name, value=str(user_id))
            for user_id, member in participants.items()
        ]
        # 全員を勝者にすると勝負にならないので、少なくとも1人は負けにする
        super().__init__(
            placeholder="勝者を選択してください（複数可）",
            options=options,
            min_values=1,
            max_values=len(options) - 1,
        )
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction):
        self.parent_view.selected = [int(v) for v in self.values]
        for option in self.options:
            option.default = option.value in self.values
        await interaction.response.edit_message(content=self.parent_view.selection_text(), view=self.parent_view)


class ResolveButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="結果を確定する", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction):
        view: WinnerSelectView = self.view
        if not view.selected:
            return await interaction.response.send_message("先に勝者を選択してください。", ephemeral=True)

        gamble = view.gamble
        winner_ids = list(view.selected)
        view.finish()

        payouts = _split_pot(gamble.pot, winner_ids)
        balances = {}
        for uid, payout in payouts.items():
            ref = db.collection("users").document(str(uid))
            balances[uid] = _add_points(db.transaction(), ref, payout)

        winners = [gamble.participants[uid] for uid in winner_ids]
        if len(winners) == 1:
            uid = winner_ids[0]
            content = (
                f"🎉 **{winners[0].display_name}** さんの勝利！ **{payouts[uid]:,}** wp を獲得しました"
                f"（現在 **{balances[uid]:,}** wp）"
            )
        else:
            names = "、".join(m.display_name for m in winners)
            content = (
                f"🎉 チーム **{names}** の勝利！ 合計 **{gamble.pot:,}** wp を {len(winners)} 人で山分けしました。"
            )
        await interaction.response.edit_message(content=content, view=view)

        amount = gamble.amount
        lines = []
        for user_id, member in gamble.participants.items():
            if user_id in payouts:
                payout = payouts[user_id]
                lines.append(
                    f"🏆 **{member.display_name}**：+{payout - amount:,} wp（獲得 {payout:,} − 掛け金 {amount:,}）"
                )
            else:
                lines.append(f"　{member.display_name}：-{amount:,} wp")

        await interaction.channel.send(f"📊 「{gamble.title}」の結果\n" + "\n".join(lines))


class VoidButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="無効試合（全員に返金）", style=discord.ButtonStyle.secondary, emoji="🚫")

    async def callback(self, interaction: discord.Interaction):
        view: WinnerSelectView = self.view
        view.finish()
        _refund_all(view.gamble.participants, view.gamble.amount)
        await interaction.response.edit_message(
            content=f"🚫 「{view.gamble.title}」は無効試合として、参加者全員に掛け金を返金しました。",
            view=view,
        )


class Gamble(commands.Cog):
    def __init__(self, bot: discord.Client):
        self.bot = bot

    @app_commands.command(name="gamble", description="賭博会を開始します（同じ通話部屋の人が参加できます）")
    @app_commands.describe(amount="1人あたりの掛け金（わくせいポイント）", title="賭博会のタイトル（省略可、例：賭けマージャン会）")
    async def gamble(self, interaction: discord.Interaction, amount: int, title: Optional[str] = None):
        host = interaction.user
        if not isinstance(host, discord.Member):
            return await interaction.response.send_message("エラーが発生しました。", ephemeral=True)

        if amount <= 0:
            return await interaction.response.send_message("1以上の掛け金を指定してください。", ephemeral=True)

        voice_state = host.voice
        if voice_state is None or voice_state.channel is None:
            return await interaction.response.send_message("通話部屋に入ってから実行してください。", ephemeral=True)

        view = GambleView(host, amount, voice_state.channel.id, title)
        await interaction.response.send_message(embed=view.build_embed(), view=view)
        view.message = await interaction.original_response()


async def setup(bot: discord.Client):
    await bot.add_cog(Gamble(bot))
