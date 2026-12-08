"""Dynamic repository routing backed by Memforge knowledge and topology."""
# 动态仓库路由
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)


def scoped_knowledge_queries(
    args: Mapping[str, Any],
    repo_hints: Iterable[str],
    *,
    product_line: str = "soulchill",
    max_projects: int = 3,
) -> list[dict[str, Any]]:
    """Build bounded knowledge searches constrained to the routed repositories."""
    base = dict(args or {})
    base["product_line"] = product_line
    repos = list(dict.fromkeys(
        str(repo).strip() for repo in repo_hints if str(repo).strip()
    ))[:max(1, max_projects)]
    requested_project = str(base.get("project_id") or "").strip()

    if requested_project and (not repos or requested_project in repos):
        return [base]
    if not repos:
        base.pop("project_id", None)
        return [base]

    try:
        requested_limit = int(base.get("limit") or 5)
    except (TypeError, ValueError):
        requested_limit = 5
    total_limit = max(1, min(requested_limit, 8))
    per_project_limit = max(1, (total_limit + len(repos) - 1) // len(repos))
    return [
        {
            **base,
            "project_id": repo,
            "limit": per_project_limit,
        }
        for repo in repos
    ]

_LEGACY_BUSINESS_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"管理后台|后台|admin|运营后台", ("live-sc-admin", "sc-admin-moa")),
    (r"用户|登录|注册|profile|账号", ("user-web", "fproject-api")),
    (r"直播间|房间|room|麦位|连麦", ("room-web", "fproject-api")),
    (r"活动|运营活动|activity", ("activity-forge", "soulchill-activity-service")),
    (r"钱包|充值|支付|提现|wallet|payment", ("wallet-web", "fproject-api")),
    # --- 前端仓库兜底映射 ---
    (r"前端.*后台|后台.*前端|admin.*fe|管理后台.*前端", ("live-sc-admin-fe", "rich-admin", "local-admin")),
    (r"前端.*充值|充值.*页面|充值.*H5|recharge.*h5", ("live-soulchill-character", "first-recharge", "sc-pci-recharge")),
    (r"前端.*活动|活动.*页面|H5.*活动|运营活动.*前端", ("live-soulchill-base", "new-soulchill-activity", "soulchill-long-activity")),
    (r"赏金|bounty|前端.*任务|任务.*H5", ("task-aggregation", "live-soulchill-base")),
    (r"邀请.*页|invite|前端.*邀请|拉新.*H5", ("live-soulchill-base",)),
    (r"sc-ui|组件库|前端.*组件|ui.*组件", ("sc-ui",)),
    (r"bridge|jsbridge|客户端.*桥|sc-bridge", ("sc-bridge",)),
    (r"游戏.*前端|game.*h5|小游戏|游戏大厅|游戏房间", ("game-room", "game-lobby", "game-activity", "game-level", "game-addons")),
    (r"礼物.*前端|gift.*h5|送礼.*页面|礼物.*收藏", ("gift-collection", "gift-game-center", "send-gift-lottery", "lotto-gift")),
    (r"svip|超级会员.*前端|会员.*页面", ("svip", "svip-avatar-banner")),
    (r"家族|family.*前端|公会.*前端|guild", ("live-soulchill-base", "new-guild-admin", "guildrank2025", "guildtask")),
    (r"分享.*页|share.*h5|前端.*分享", ("live-soulchill-base",)),
    (r"sc-business|业务组件|前端.*公共|商城|nobility|贵族", ("sc-business",)),
    (r"幸运|lucky|转盘|抽奖.*前端|jackpot", ("lucky-game-challenge", "lucky-game-weekly", "newluckycoin", "jackpot2026", "turntable-upgrade")),
    (r"个人中心|personal.*center|签到|反馈", ("personal-center",)),
    (r"排行榜|rank.*list|排行|pk.*排名", ("rank-list",)),
    (r"主播.*中心|anchor.*center|主播.*任务", ("task-aggregation",)),
    (r"角色|character|soul币|stars|提现|withdraw", ("live-soulchill-character",)),
    (r"等级.*聚合|level.*aggregation|魅力等级|用户等级", ("level-aggregation",)),
    (r"新手引导|newbie.*guide|回流.*用户|returning", ("task-aggregation", "landing-popup-aggregation")),
    (r"隐私|privacy|账号.*安全|account.*security", ("privacy-settings", "account-security-center", "account-appeal", "close-account")),
    (r"房间.*等级|room.*level|房间.*成员|room.*member", ("room-level", "room-members", "room-task")),
    (r"直播.*投票|vote|卡拉ok|karaoke", ("vote-for-stream", "karaoke")),
    (r"bug.*report|bug.*上报", ("sc-bug-report", "amar-bug-report", "heybud-bug-report", "yaahlan-bug-report")),
    (r"前端.*仓库|前端.*代码|H5.*代码|web.*代码", ("live-soulchill-character", "live-soulchill-base", "sc-business")),
    # --- 高频页面/功能关键词 → 精确仓库定位 ---
    # live-soulchill-character
    (r"灵魂测试|灵魂匹配|性格测试|灵魂卡|soul.*test", ("live-soulchill-character",)),
    (r"火箭|rocket.*draw|rocket.*up|boom.*rocket", ("live-soulchill-character",)),
    (r"提现|withdraw|提现.*记录|提现.*规则", ("live-soulchill-character",)),
    (r"交易明细|财富等级|币商充值|代充中心", ("live-soulchill-character",)),
    (r"转盘|rotate|旋转.*抽奖", ("live-soulchill-character", "probability", "turntable-upgrade")),
    # live-soulchill-base
    (r"抽卡|draw.*card|卡牌", ("live-soulchill-base",)),
    (r"祝福袋|blessing.*bag|福袋", ("live-soulchill-base",)),
    (r"充值.*返利|recharge.*rebate|football.*rebate|天天充值|首充抽卡", ("live-soulchill-base",)),
    (r"礼物之王|礼物盲盒|礼物图鉴|点亮图鉴", ("live-soulchill-base",)),
    (r"信誉分|社交达人|7天挑战|7日活跃|今日心愿", ("live-soulchill-base",)),
    (r"邀请.*新朋友|召回.*老朋友|邀请码|被邀请人.*奖励", ("live-soulchill-base",)),
    (r"星光值|PK.*规则|开播提醒|视频认证", ("live-soulchill-base",)),
    # sc-business
    (r"道具商店|挂饰|头像框|座驾|聊天框|麦位.*光圈|尾灯", ("sc-business",)),
    (r"情侣小店|心动.*CP|心动值|戒指|分手卡", ("sc-business",)),
    (r"靓号|special.*id", ("sc-business",)),
    (r"金币.*兑|coin.*to.*gem|gem.*exchange|薪资兑换", ("sc-business",)),
    (r"贵族|nobility|爵位|子爵|伯爵|侯爵|公爵", ("sc-business",)),
    (r"配饰|accessory|我的道具", ("sc-business",)),
    # personal-center
    (r"签到|sign.*in|daily.*sign|新签到", ("personal-center",)),
    (r"faq|常见问题|帮助中心|ai.*help|在线客服|官方客服", ("personal-center",)),
    (r"个人中心.*充值|7天充值礼包|累计充值.*礼包|回流.*充值|钻价调整", ("personal-center",)),
    (r"问题反馈|幸运宝箱|专属礼包", ("personal-center",)),
    # level-aggregation
    (r"等级.*聚合|level.*aggregation|魅力等级|用户等级", ("level-aggregation",)),
    (r"财富等级|等级特权|升级攻略|等级.*经验", ("level-aggregation",)),
    # svip
    (r"SVIP.*值|SVIP.*特权|SVIP.*名人榜|周任务宝箱|周水晶宝箱", ("svip",)),
    (r"升级狂欢|banner.*show|SVIP.*专属|SVIP.*勋章|SVIP.*座驾", ("svip", "svip-avatar-banner")),
    # rank-list
    (r"礼物墙|礼物.*点亮|礼物.*冠名|礼物荣誉", ("rank-list",)),
    (r"家族活跃榜|小时榜|房间.*贡献榜|财富榜|魅力榜", ("rank-list",)),
    (r"PK.*周榜|大乱斗|个人.*挑战|房间.*挑战|战力值", ("rank-list",)),
    (r"收藏家|王座.*麦位|金币榜", ("rank-list",)),
    # task-aggregation
    (r"回流.*用户|回流.*主播|回流.*任务|returning.*user|老用户.*引导", ("task-aggregation",)),
    (r"新手.*任务|newbie.*task|新人.*引导", ("task-aggregation",)),
    (r"迎新.*任务|迎新|welcome.*mission", ("task-aggregation",)),
    (r"超级新星|超星.*主播|superstar.*host", ("task-aggregation",)),
    (r"成长工具|成长学院|growth.*tool|growth.*academy", ("task-aggregation",)),
    (r"PDD.*奖励|新主播.*现金|新主播.*奖励|加速.*提现", ("task-aggregation",)),
    (r"签到.*打卡|累计.*签到|新手.*签到", ("task-aggregation",)),
    (r"转退会|转会.*规则|退会.*规则|结算.*金币|预估.*薪资", ("task-aggregation",)),
    (r"福利.*任务|welfare.*task|任务.*中心", ("task-aggregation",)),
    # new-guild-admin
    (r"公会后台|公会中心|agency.*backstage|经纪人中心", ("new-guild-admin",)),
    (r"主播管理|主播申请|邀请入会|踢出公会|异常主播", ("new-guild-admin",)),
    (r"薪资表|薪资结算|薪资.*ID|回执单|币商代发薪", ("new-guild-admin",)),
    (r"子母公会|母公会|子公会|分成比例|公会目标|公会分组", ("new-guild-admin",)),
    (r"公会.*工资|guild.*salary|guild.*payroll|主播.*工资", ("new-guild-admin",)),
    # close-account
    (r"注销.*账号|账号.*删除|logoff|注销条件|注销.*冷静期", ("close-account",)),
    # privacy-settings
    (r"榜单.*隐身|进房.*隐身|定向隐身|神秘人|Mr\.X", ("privacy-settings",)),
    (r"防追踪|防跟踪|防打扰|打招呼设置|隐藏.*财富|隐藏.*注册", ("privacy-settings",)),
    # room-task / room-level / room-members
    (r"房间.*任务|房间.*日常|活跃值|房主.*奖励|开宝箱", ("room-task",)),
    (r"房间.*经验|房间.*升级|房间徽章|房间.*特权", ("room-level",)),
    (r"申请.*上麦|上麦.*申请|成员列表", ("room-members",)),
    # text-chat
    (r"文字.*聊天|text.*chat|soul.*mate|灵魂.*伴侣", ("text-chat",)),
    (r"SoulMate|灵魂契合|灵魂任务|招呼.*次数|招呼系统|恋爱铃", ("text-chat",)),
    # close-friendship / intimate-relationship
    (r"关系信物|分手卡|兄弟关系|兄妹关系|亲密.*等级|荣耀榜", ("closest-friendship",)),
    (r"亲密.*关系|intimate|亲密.*好友|亲密.*周榜|宣发榜单", ("intimate-relationship", "closest-friendship")),
    # probability / world-football
    (r"概率|probability|horse|赛马", ("probability",)),
    (r"SoulChill.*Cup|押注|血条|火力值|幸运大奖轮", ("probability",)),
    (r"天下足球|冠军联赛|champions.*league|旋转足球", ("world-football", "new-soulchill-activity")),
    # lucky-game 精确定位
    (r"猜猜乐|猜硬币|正面反面|heads.*tails|猜牌", ("newluckycoin",)),
    (r"超级转盘|单人转盘|好运时刻|超能时刻|擂主", ("turntable-upgrade",)),
    (r"送礼抽大奖|8宫格|面板.*礼物.*抽|自然周奖励", ("send-gift-lottery",)),
    (r"赏金猎人|彩票礼物|幸运号码|手气王|lotto", ("lotto-gift",)),
    (r"挑战赛.*奖金|rich.*tycoon|bonus.*加成|游戏.*挑战赛", ("lucky-game-challenge",)),
    (r"游戏周奖池|黄金通行证|game.*pass|每周抽奖", ("lucky-game-weekly",)),
    # gift repos
    (r"双向礼物|幸运宝箱.*送礼|连送奖励|互动礼物|幸运礼物", ("two-way-gift",)),
    (r"礼物升级|升级.*礼物|升级版礼物", ("upgrade-gift",)),
    # seckill / points-store / red-packet-rain
    (r"秒杀|seckill|限时.*抢购|秒杀大厅|往期秒杀", ("seckill",)),
    (r"积分.*商城|points.*store|积分.*兑换|积分.*记录|贵族兑换", ("points-store",)),
    (r"红包.*雨|red.*packet|red.*bag|官方红包|抢红包", ("red-packet-rain",)),
    # payment repos
    (r"PCI.*充值|信用卡.*充值|卡号管理|Stripe.*支付|PayerMax", ("sc-pci-recharge",)),
    (r"首充.*礼包|首充弹窗|月首充|首充.*特权|多档位首充", ("first-recharge",)),
    # game-level / game-addons
    (r"游戏等级|游戏返水|游戏积分|游戏.*神秘人|游戏.*排行", ("game-level",)),
    (r"游戏探索|游戏预热|游戏挑战|倍数挑战|游戏之王|game.*king|游戏优惠券", ("game-addons",)),
    # activity repos
    (r"周星榜|周星|碎片.*兑换|单轮盘", ("new-soulchill-activity",)),
    (r"名人堂|CP.*月榜|火箭之王|充值补贴|星运充值|活动条|LiveBar", ("soulchill-long-activity",)),
    (r"慈善|祈福|斋月签到|斋月福利|点亮.*家庭|开斋派对", ("ramadan2026",)),
    (r"冠军之路|球场之星|一水晶夺宝|黄金搭档|家族竞技场", ("world-cup-carnival-2026",)),
    # rich-admin / local-admin
    (r"data.*statistics|数据.*统计|数据.*报表", ("rich-admin",)),
    (r"gift.*play|礼物.*玩法|概率.*分配", ("rich-admin",)),
    (r"活动管理|模版活动|充值追溯|潜力用户|激励档位", ("rich-admin",)),
    (r"注册用户管理|Watchmen|举报处罚|薪资.*调整|配件下发|风控查询", ("local-admin",)),
    # bug-report
    (r"问题反馈.*工单|线上问题|今日值班|问题.*汇总", ("sc-bug-report", "yaahlan-bug-report")),
    # --- PK / 竞技 ---
    (r"国家.*PK|国家.*榜单|国家守护者|国家大使|国家晋级", ("countrypk",)),
    (r"竞技之王|PK.*King|KingOfPk|PK.*积分|PK.*收礼", ("pk-king",)),
    (r"视频房.*PK|PK.*Queen|PK.*战绩|主播战绩榜|最佳贡献榜", ("video2024",)),
    (r"视频.*公会榜|公会收入榜|公会拉新榜|视频房.*收礼", ("video-guild-rank",)),
    # --- 主播功能 ---
    (r"主播.*挂机|AFK|挂机检测|挂机弹窗", ("anchor-afk",)),
    (r"主播月榜|麦时榜|收入榜|主播.*排名.*月", ("anchor-monthly-ranking",)),
    (r"主播心愿|心愿单|心愿礼物|心愿.*重置", ("host-wish",)),
    (r"麦时王|谁是麦时王|开播时长.*排名", ("miketime",)),
    # --- 房间互动游戏 ---
    (r"怪兽攻击|攻打怪兽|首杀|绝杀|战斗大厅|攻击.*怪兽", ("room-monster2025",)),
    (r"超级赢家|super.*winner|转盘淘汰|房间.*轮盘|roulette", ("super-winner-spinning-wheel",)),
    (r"保护城堡|守护城堡|protect.*castle|贡献值.*瓜分", ("protect-castle", "protectcastle2026")),
    (r"海盗船|攻打海盗船|pirate.*ship", ("pirate-ship",)),
    (r"魔法礼物|随机送礼|随机麦上", ("random-speaker-gift",)),
    # --- 小游戏 / 老虎机 ---
    (r"YumYum|yumyum|美食.*老虎机", ("yumyum",)),
    (r"康乐球|carrom|击球器|白子黑子", ("carrom",)),
    (r"飞行棋|ludo|掷骰.*走子", ("pixi-ludo", "ludo-3d")),
    (r"水果大战|fruit.*battle|水果.*老虎机", ("fruit-war",)),
    (r"羊羊冲刺|sheep.*dash|选羊赛跑", ("sheep-dash",)),
    (r"Frenzy.*Lion|Frenzy.*Slot|老虎机.*活动", ("slot-activity",)),
    (r"财富大亨|rich.*tycoon|大赢家", ("rich-tycoon", "lucky-game-challenge")),
    (r"游戏通行证|game.*pass|免费通行证|黄金通行证.*奖励", ("game-pass",)),
    (r"游戏服|fe-game-server|wsTicket|wsAuth|断线重连.*房间", ("fe-game-server",)),
    # --- 足球生态 ---
    (r"足球全明星|soccer.*all.*stars|点球大战|penalty.*shootout", ("football-star",)),
    (r"超级世界杯|金球道具|football.*card|jackpot.*足球", ("football-card-draw",)),
    (r"足球瓜分|divideAct|奖池瓜分.*足球", ("split-football-pool",)),
    # --- 星座 / CP / 社交活动 ---
    (r"星座.*活动|勋章.*点亮|魔法许愿|星主.*榜|星主.*代言", ("constellation2026",)),
    (r"真爱.*CP|CP.*任务|环球旅行.*任务|充值返钻", ("long-activity",)),
    (r"双礼物|双礼物榜|King.*List.*Queen", ("doublegift",)),
    # --- 彩票 / 靓号活动 / 充值礼包 ---
    (r"彩票机|彩票机宣发|九宫格.*抽奖|送出.*礼物获得.*积分", ("ticket-public",)),
    (r"靓号活动|自选靓号|充值达档.*靓号|靓号.*续费", ("nicenumber",)),
    (r"充值礼包|惊喜礼包|惊喜大礼包|合力解锁", ("rechargepack",)),
    # --- 荣誉 / 殿堂 ---
    (r"荣誉殿堂|当月名人|历史名人|充值.*Top10", ("hall-of-honor",)),
    (r"水晶狂欢|水晶秘宝|秘宝钥匙|秘宝殿堂", ("crystal-carnival",)),
    # --- 活动模板 / 定制活动 ---
    (r"任务活动|活动任务.*模版|styleId|businessId", ("taskactivity",)),
    (r"定制化.*活动|砸金蛋|开礼盒|骰子闯关|大富翁|国旗争夺", ("custom-activity",)),
    (r"通用活动.*模板|通用榜单|templateAct|comAward", ("common-activity",)),
    (r"活动组件库|活动资产|ComTop|CommonRank|activity.*reskin", ("activity-code-assets",)),
    # --- 节日活动 ---
    (r"开斋节|开斋旅行|开斋礼包|开斋.*榜单|骰子地图", ("eid2026",)),
    (r"万圣节|恶魔南瓜|南瓜点灯|砸南瓜|猜恶魔|糖果兑换", ("halloween2025",)),
    (r"2026新年|2026.*新年|许愿抽奖|许愿卡", ("2026newyear",)),
    (r"家族狂欢|家族.*藏宝图|家族.*每日宝箱", ("family-carnival-2025",)),
    # An unqualified anniversary query must not silently route to last year's page.
    # Current/latest discovery comes from TeamLens and the dynamic repository catalog.
    (r"6周年|2025.*周年|周年.*2025", ("anniversary2025",)),
    (r"年度盛典.*榜|荣耀殿堂|盛典.*名人堂|神豪榜|巨星主播", ("annualhonor2025v2.0",)),
    # --- 违规 / 申诉 ---
    (r"违规.*申诉|违规详情|处罚结果|解封.*时间|punishId", ("im-open-h5",)),
    # --- 基础设施 / 工具 ---
    (r"日志回捞|回捞任务|客户端日志|日志捞取", ("log-platform",)),
    (r"骨架屏|safari.*白屏|dev-proxy|sc-ai-sync", ("sc-cli-plugins",)),
    (r"指南针|礼拜方向|Qibla|方向传感器", ("worship-tools",)),
    # --- 其他 ---
    (r"悅聲星球|JoyVoice|joy.*voice", ("joy-voice",)),
    # misc existing
    (r"公会.*排行|guild.*rank|公会.*排名", ("guildrank2025", "guild-daily-rank2026", "soulchill-long-activity")),
    (r"world.*cup|世界杯|足球.*活动|football.*activity", ("world-cup-carnival-2026", "world-football", "football-activity-2026")),
    (r"ramadan|斋月|开斋", ("ramadan2026", "ramadan2025", "ramadan-prayer-tools")),
    (r"ceremony|盛典|年度盛典", ("ceremony2025", "ceremony2025-building")),
    # --- 废弃仓库 → 重定向到新仓库 ---
    (r"newbie-guide|newbie.*guide.*仓库", ("task-aggregation",)),
    (r"returning-users|returning.*users.*仓库|回流.*仓库", ("task-aggregation",)),
    (r"dealer-self-withdraw|经销商.*自提", ("mdp-trade",)),
    (r"recharge-channel|充值.*渠道.*仓库", ("mdp-trade",)),
    (r"stripe-apple-pay|stripe.*apple", ("mdp-trade",)),
    (r"first-charge-guidance|首充.*引导.*仓库", ("first-recharge",)),
)
_LEGACY_GENERIC_FAILURE_HINT = (
    r"bug|缺陷|报错|异常|错误|根因|排查",
    ("fproject-api", "room-web", "user-web"),
)
_GENERIC_ALIASES = {
    "activity", "admin", "common", "payment", "profile", "room",
    "service", "soulchill", "user", "web",
}
_PREVIOUS_REPO_REFERENCE = re.compile(
    r"这个仓库|该仓库|这个项目|该项目|上述仓库|上面的?仓库|刚才的?仓库|this repo|same repo",
    re.IGNORECASE,
)
_EXPLICIT_REPO_LABEL = re.compile(
    r"(?P<name>[A-Za-z0-9][A-Za-z0-9._/-]{2,})\s*"
    r"(?:仓库|项目|repo(?:sitory)?)",
    re.IGNORECASE,
)
_KNOWLEDGE_LIMIT = int(os.getenv("REPO_ROUTER_KNOWLEDGE_LIMIT", "8"))
_CATALOG_TTL_S = int(os.getenv("REPO_ROUTER_CATALOG_TTL_S", "300"))
_ROUTER_TIMEOUT_S = float(os.getenv("REPO_ROUTER_TIMEOUT_S", "5"))


@dataclass(frozen=True)
class RepositoryRecord:
    repo_id: str
    display_name: str
    tech_stack: str = ""
    layer_name: str = ""
    description: str = ""
    local_path: str = ""


@dataclass(frozen=True)
class RepositoryEdge:
    from_repo_id: str
    to_repo_id: str
    protocol: str = ""
    confidence: float = 0.5


@dataclass
class RepoCandidate:
    repo_id: str
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)
    pinned: bool = False

    def add(self, score: float, reason: str, source: str, *, pinned: bool = False) -> None:
        self.score = max(self.score, score)
        if reason and reason not in self.reasons:
            self.reasons.append(reason)
        if source:
            self.sources.add(source)
        self.pinned = self.pinned or pinned

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_id": self.repo_id,
            "score": round(min(1.0, self.score), 4),
            "reasons": self.reasons,
            "sources": sorted(self.sources),
            "pinned": self.pinned,
        }


@dataclass(frozen=True)
class RepoRouteResult:
    selected_repos: list[str]
    candidates: list[RepoCandidate]
    confidence: float
    used_dynamic_catalog: bool
    used_knowledge_search: bool
    fallback_used: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected_repos": self.selected_repos,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "confidence": round(self.confidence, 4),
            "used_dynamic_catalog": self.used_dynamic_catalog,
            "used_knowledge_search": self.used_knowledge_search,
            "fallback_used": self.fallback_used,
        }

    def prompt_hint(self) -> str:
        if not self.selected_repos:
            return ""
        reason_lines = []
        for candidate in self.candidates[:3]:
            reason = "；".join(candidate.reasons[:2]) or "动态仓库路由"
            reason_lines.append(f"- {candidate.repo_id}: {reason}")
        return (
            "[Repository Route]\n"
            f"优先仓库（完整 repoId）: {', '.join(self.selected_repos)}。\n"
            + "\n".join(reason_lines)
            + "\n优先在这些仓库中检索；扩展到其他仓库前必须有知识库、代码或拓扑证据。"
        )


class RepositoryCatalog:
    def __init__(
        self,
        records: Iterable[RepositoryRecord] = (),
        edges: Iterable[RepositoryEdge] = (),
    ) -> None:
        self.records = {record.repo_id: record for record in records if record.repo_id}
        self.edges = list(edges)
        self._repo_ids_lower = {repo_id.lower(): repo_id for repo_id in self.records}
        aliases: dict[str, list[str]] = defaultdict(list)
        for record in self.records.values():
            values = {
                record.repo_id,
                record.display_name,
                record.repo_id.rsplit("/", 1)[-1],
            }
            parts = record.repo_id.split("/")
            if len(parts) >= 2:
                values.add("/".join(parts[-2:]))
            for value in values:
                normalized = _normalize_repo_token(value).lower()
                if normalized and record.repo_id not in aliases[normalized]:
                    aliases[normalized].append(record.repo_id)
        self._aliases = dict(aliases)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "RepositoryCatalog":
        records = []
        for node in payload.get("nodes", []) if isinstance(payload, Mapping) else []:
            if not isinstance(node, Mapping) or node.get("isHidden") is True:
                continue
            records.append(RepositoryRecord(
                repo_id=str(node.get("repoId", "")).strip(),
                display_name=str(node.get("displayName", "")).strip(),
                tech_stack=str(node.get("techStack", "") or "").strip(),
                layer_name=str(node.get("layerName", "") or "").strip(),
                description=str(node.get("description", "") or "").strip(),
                local_path=str(node.get("localPath", "") or "").strip(),
            ))
        edges = []
        for edge in payload.get("edges", []) if isinstance(payload, Mapping) else []:
            if not isinstance(edge, Mapping) or edge.get("isHidden") is True:
                continue
            try:
                confidence = float(edge.get("confidence", 0.5))
            except (TypeError, ValueError):
                confidence = 0.5
            edges.append(RepositoryEdge(
                from_repo_id=str(edge.get("fromRepoId", "")).strip(),
                to_repo_id=str(edge.get("toRepoId", "")).strip(),
                protocol=str(edge.get("protocol", "") or "").strip(),
                confidence=min(1.0, max(0.0, confidence)),
            ))
        return cls(records, edges)

    def resolve(self, value: str) -> list[str]:
        normalized = _normalize_repo_token(value).lower()
        if not normalized:
            return []
        exact = self._repo_ids_lower.get(normalized)
        if exact:
            return [exact]
        aliases = self._aliases.get(normalized)
        if aliases:
            return list(aliases)
        suffix = "/" + normalized
        return [
            repo_id for repo_id in self.records
            if repo_id.lower().endswith(suffix)
        ]

    def outgoing(self, repo_id: str) -> list[RepositoryEdge]:
        return [edge for edge in self.edges if edge.from_repo_id == repo_id]

    def incoming(self, repo_id: str) -> list[RepositoryEdge]:
        return [edge for edge in self.edges if edge.to_repo_id == repo_id]


_catalog_cache: dict[str, tuple[float, RepositoryCatalog]] = {}


def reset_repo_catalog_cache() -> None:
    _catalog_cache.clear()


def _normalize_repo_token(value: str) -> str:
    token = str(value or "").strip().strip("'\"`[](){}<>,;:")
    token = re.sub(r"^https?://git\.wemomo\.com/", "", token, flags=re.IGNORECASE)
    token = re.sub(r"\.git(?:[?#].*)?$", "", token, flags=re.IGNORECASE)
    return token.strip("/")


def _tool_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        content = value.get("content")
        if isinstance(content, list):
            parts = [
                str(item.get("text", ""))
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            if parts:
                return "\n".join(parts)
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif getattr(item, "type", None) == "text":
                parts.append(str(getattr(item, "text", "")))
        if parts:
            return "\n".join(parts)
        return json.dumps(value, ensure_ascii=False, default=str)
    content = getattr(value, "content", None)
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif getattr(item, "type", None) == "text":
                parts.append(str(getattr(item, "text", "")))
        if parts:
            return "\n".join(parts)
    return str(value)


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict) and "content" not in value:
        return value
    text = _tool_text(value).strip()
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            parsed = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def extract_repo_tags(value: Any) -> list[str]:
    payload = _json_object(value)
    repos = []
    for result in payload.get("results", []) if isinstance(payload, dict) else []:
        if not isinstance(result, Mapping):
            continue
        for tag in result.get("tags", []) or []:
            if isinstance(tag, str) and tag.startswith("repo:"):
                repos.append(_normalize_repo_token(tag[5:]))
    if not repos:
        repos.extend(
            _normalize_repo_token(match)
            for match in re.findall(r"repo:([^\s\"'\],}]+)", _tool_text(value))
        )
    return list(dict.fromkeys(repo for repo in repos if repo))


def legacy_repo_hints(
    message: str,
    known_repo_names: Iterable[str] = (),
    *,
    max_repos: int = 5,
) -> list[str]:
    lower = (message or "").lower()
    hints = []
    for repo in known_repo_names:
        pattern = r"(?<![\w.-])" + re.escape(repo.lower()) + r"(?![\w.-])"
        if re.search(pattern, lower) and repo not in hints:
            hints.append(repo)
    matched_business = False
    for pattern, repos in _LEGACY_BUSINESS_HINTS:
        if re.search(pattern, lower, re.IGNORECASE):
            matched_business = True
            for repo in repos:
                if repo not in hints:
                    hints.append(repo)
    generic_pattern, generic_repos = _LEGACY_GENERIC_FAILURE_HINT
    if not matched_business and re.search(generic_pattern, lower, re.IGNORECASE):
        for repo in generic_repos:
            if repo not in hints:
                hints.append(repo)
    return hints[:max_repos]


def previous_repos_from_events(events: Iterable[Mapping[str, Any]]) -> list[str]:
    for event in reversed(list(events or [])):
        if event.get("type") != "repo_route":
            continue
        repos = event.get("selected_repos")
        if isinstance(repos, list):
            return [repo for repo in repos if isinstance(repo, str) and repo]
    return []


async def _load_catalog(tools: Mapping[str, Any], product_line: str) -> RepositoryCatalog:
    now = time.monotonic()
    cached = _catalog_cache.get(product_line)
    if cached and cached[0] > now:
        return cached[1]
    topology = tools.get("query_topology")
    if topology is None:
        return RepositoryCatalog()
    try:
        result = await asyncio.wait_for(topology.ainvoke({
            "product_line": product_line,
            "include": ["all"],
            "format": "json",
        }), timeout=_ROUTER_TIMEOUT_S)
        catalog = RepositoryCatalog.from_payload(_json_object(result))
        if catalog.records:
            _catalog_cache[product_line] = (now + _CATALOG_TTL_S, catalog)
        return catalog
    except (asyncio.TimeoutError, ValueError, TypeError) as exc:
        logger.warning("Repository topology load failed: %s", exc)
        return RepositoryCatalog()
    except Exception as exc:
        logger.exception("Unexpected repository topology failure: %s", exc)
        return RepositoryCatalog()


async def _search_knowledge(
    message: str,
    tools: Mapping[str, Any],
    product_line: str,
) -> dict[str, Any]:
    search = tools.get("search_knowledge")
    if search is None:
        return {}
    try:
        result = await asyncio.wait_for(search.ainvoke({
            "query": (message or "")[:1600],
            "product_line": product_line,
            "limit": _KNOWLEDGE_LIMIT,
        }), timeout=_ROUTER_TIMEOUT_S)
        return _json_object(result)
    except (asyncio.TimeoutError, ValueError, TypeError) as exc:
        logger.warning("Repository knowledge search failed: %s", exc)
        return {}
    except Exception as exc:
        logger.exception("Unexpected repository knowledge failure: %s", exc)
        return {}


def _explicit_repo_ids(message: str, catalog: RepositoryCatalog) -> list[str]:
    text = message or ""
    lower = text.lower()
    matches = []
    urls = re.findall(r"https?://git\.wemomo\.com/[^\s>)\]}]+", text, re.IGNORECASE)
    for value in urls:
        normalized = _normalize_repo_token(value)
        matches.extend(catalog.resolve(normalized) or ([normalized] if "/" in normalized else []))
    for match in _EXPLICIT_REPO_LABEL.finditer(text):
        normalized = _normalize_repo_token(match.group("name"))
        if normalized.lower() in _GENERIC_ALIASES:
            continue
        matches.extend(catalog.resolve(normalized) or [normalized])
    for repo_id in catalog.records:
        pattern = (
            r"(?<![A-Za-z0-9._/-])"
            + re.escape(repo_id.lower())
            + r"(?![A-Za-z0-9._/-])"
        )
        if re.search(pattern, lower):
            matches.append(repo_id)
    for alias, repo_ids in catalog._aliases.items():
        if alias in _GENERIC_ALIASES or len(alias) < 4 or "/" in alias:
            continue
        pattern = r"(?<![\w.-])" + re.escape(alias) + r"(?![\w.-])"
        if re.search(pattern, lower):
            matches.extend(repo_ids)
    return list(dict.fromkeys(matches))


def _layer_boost(message: str, record: Optional[RepositoryRecord]) -> tuple[float, str]:
    if record is None:
        return 0.0, ""
    text = (message or "").lower()
    layer = record.layer_name.lower()
    stack = record.tech_stack.lower()
    if re.search(r"\bios\b|iphone|swift|objective-c|苹果客户端", text):
        if any(marker in stack for marker in ("ios", "swift", "objective-c")):
            return 0.28, "平台匹配 iOS/客户端"
    if re.search(r"android|安卓|kotlin", text):
        if any(marker in stack for marker in ("android", "kotlin")):
            return 0.28, "平台匹配 Android/客户端"
    if re.search(r"h5|前端|页面|vue|react|typescript|javascript|ui", text):
        if "前端" in layer or stack in {"vue", "react", "typescript", "javascript"}:
            return 0.16, "层级匹配前端页面"
    if re.search(r"管理后台|运营后台|admin", text):
        if "管理后台" in layer:
            return 0.16, "层级匹配管理后台"
    if re.search(r"服务端|后端|web api|moa|rpc|接口", text):
        if any(value in layer for value in ("接口", "微服务", "rpc", "支付")):
            return 0.10, "层级匹配服务端"
    return 0.0, ""


def _platform_catalog_candidates(
    message: str,
    catalog: RepositoryCatalog,
) -> list[tuple[str, str]]:
    text = (message or "").lower()
    if re.search(r"\bios\b|iphone|swift|objective-c|苹果客户端", text):
        platform = "iOS"
        markers = ("ios", "swift", "objective-c")
    elif re.search(r"android|安卓|kotlin", text):
        platform = "Android"
        markers = ("android", "kotlin")
    else:
        return []

    matches = []
    for record in catalog.records.values():
        stack = record.tech_stack.lower()
        if any(marker in stack for marker in markers):
            matches.append((record.repo_id, f"拓扑平台匹配 {platform} 客户端"))
    return matches


def _candidate(
    candidates: dict[str, RepoCandidate],
    repo_id: str,
) -> RepoCandidate:
    if repo_id not in candidates:
        candidates[repo_id] = RepoCandidate(repo_id=repo_id)
    return candidates[repo_id]


async def route_repositories(
    message: str,
    tools: Mapping[str, Any],
    *,
    explicit_message: Optional[str] = None,
    previous_repos: Iterable[str] = (),
    allowed_repos: Iterable[str] = (),
    product_line: str = "soulchill",
    max_repos: int = 3,
) -> RepoRouteResult:
    """Select a bounded repository set without exposing the full catalog to an LLM."""
    catalog, knowledge = await asyncio.gather(
        _load_catalog(tools, product_line),
        _search_knowledge(message, tools, product_line),
    )
    candidates: dict[str, RepoCandidate] = {}
    allowed_ids = set()
    for allowed in allowed_repos:
        allowed_ids.update(
            catalog.resolve(allowed) or ([allowed] if not catalog.records else [])
        )

    for repo_id in _explicit_repo_ids(
        message if explicit_message is None else explicit_message,
        catalog,
    ):
        _candidate(candidates, repo_id).add(
            1.0, "用户显式提到仓库名或路径", "explicit", pinned=True,
        )

    for repo_id, reason in _platform_catalog_candidates(message, catalog):
        _candidate(candidates, repo_id).add(
            0.60, reason, "topology",
        )

    results = knowledge.get("results", []) if isinstance(knowledge, dict) else []
    for rank, result in enumerate(results[:_KNOWLEDGE_LIMIT]):
        if not isinstance(result, Mapping):
            continue
        tagged_repos = extract_repo_tags({"results": [result]})
        for tagged_repo in tagged_repos:
            resolved = catalog.resolve(tagged_repo)
            if not resolved and not catalog.records:
                resolved = [tagged_repo]
            for repo_id in resolved:
                score = max(0.45, 0.76 - rank * 0.055)
                try:
                    confidence = float(result.get("confidence", 0.0))
                except (TypeError, ValueError):
                    confidence = 0.0
                score += min(0.06, max(0.0, confidence) * 0.08)
                title = str(result.get("title", "")).strip()
                reason = f"知识库语义命中: {title}" if title else "知识库语义命中"
                _candidate(candidates, repo_id).add(score, reason, "knowledge")

    references_previous_repo = bool(_PREVIOUS_REPO_REFERENCE.search(message or ""))
    for rank, previous in enumerate(previous_repos):
        resolved = catalog.resolve(previous) or ([previous] if not catalog.records else [])
        for repo_id in resolved:
            primary_reference = references_previous_repo and rank == 0
            _candidate(candidates, repo_id).add(
                0.94 if primary_reference else max(0.42, 0.50 - rank * 0.03),
                "用户指代上一轮主仓库" if primary_reference else "上一轮已选择该仓库",
                "conversation",
                pinned=primary_reference,
            )

    fallback_used = False
    for rank, hint in enumerate(legacy_repo_hints(message)):
        resolved = catalog.resolve(hint) or ([hint] if not catalog.records else [])
        for repo_id in resolved:
            fallback_used = True
            _candidate(candidates, repo_id).add(
                max(0.12, 0.22 - rank * 0.02),
                "旧业务关键词兜底",
                "legacy",
            )

    for candidate in candidates.values():
        boost, reason = _layer_boost(message, catalog.records.get(candidate.repo_id))
        if boost:
            candidate.score += boost
            candidate.add(candidate.score, reason, "layer")

    if allowed_ids:
        candidates = {
            repo_id: candidate
            for repo_id, candidate in candidates.items()
            if repo_id in allowed_ids
        }

    primary = sorted(
        candidates.values(),
        key=lambda item: (not item.pinned, -item.score, item.repo_id),
    )[:2]
    include_incoming = bool(re.search(r"影响|谁调用|上游|入口|客户端|前端", message or ""))
    for root in primary:
        edges = catalog.outgoing(root.repo_id)
        if include_incoming:
            edges += catalog.incoming(root.repo_id)
        for edge in sorted(edges, key=lambda item: item.confidence, reverse=True)[:2]:
            neighbor = (
                edge.to_repo_id if edge.from_repo_id == root.repo_id
                else edge.from_repo_id
            )
            if neighbor not in catalog.records or (allowed_ids and neighbor not in allowed_ids):
                continue
            score = min(0.58, root.score * edge.confidence * 0.55)
            direction = "下游" if edge.from_repo_id == root.repo_id else "上游"
            reason = f"拓扑{direction}: {edge.protocol or '依赖关系'}"
            _candidate(candidates, neighbor).add(score, reason, "topology")

    ordered = sorted(
        candidates.values(),
        key=lambda item: (not item.pinned, -item.score, item.repo_id),
    )
    selected = [candidate.repo_id for candidate in ordered[:max(1, max_repos)]]
    confidence = min(1.0, ordered[0].score) if ordered else 0.0
    return RepoRouteResult(
        selected_repos=selected,
        candidates=ordered,
        confidence=confidence,
        used_dynamic_catalog=bool(catalog.records),
        used_knowledge_search=bool(results),
        fallback_used=fallback_used,
    )
