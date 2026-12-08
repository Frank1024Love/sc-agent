"""Pipeline 状态定义 — 多阶段分析 Agent 的结构化状态。"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class SafetyLevel(str, Enum):
    SAFE = "safe"
    SUSPICIOUS = "suspicious"
    MALICIOUS = "malicious"


class UserIntent(str, Enum):
    ASK = "ask"
    ANALYZE = "analyze"
    FIX = "fix"
    REVIEW = "review"


class TaskType(str, Enum):
    SIMPLE_QUERY = "simple_query"
    CODE_SEARCH = "code_search"
    BUG_ANALYSIS = "bug_analysis"
    CODE_FIX = "code_fix"
    ARCHITECTURE = "architecture"
    EXPLANATION = "explanation"


HIGH_RISK_DOMAINS = frozenset([
    "payment", "order", "permission", "auth", "risk_control",
    "task_dispatch", "data_consistency", "transaction", "lock", "concurrency",
])


@dataclass
class ModelRouteInput:
    """selectModel 的输入，各节点在调用模型前构造此对象。"""
    node: str
    risk_level: RiskLevel = RiskLevel.LOW
    confidence: float = 1.0
    repo_count: int = 0
    candidate_file_count: int = 0
    search_count: int = 0
    needs_code_change: bool = False
    verification_failed: bool = False
    user_intent: UserIntent = UserIntent.ASK
    is_cross_repo: bool = False
    is_production_issue: bool = False
    domains: list[str] = field(default_factory=list)


@dataclass
class SearchBudget:
    """检索预算 — 防止 Agent 无限搜索。"""
    max_search_count: int = 6
    max_repo_count: int = 3
    max_candidate_file_count: int = 15
    max_file_read_count: int = 10
    max_analysis_round: int = 2

    current_search_count: int = 0
    current_repo_count: int = 0
    current_candidate_file_count: int = 0
    current_file_read_count: int = 0
    current_analysis_round: int = 0

    @property
    def search_exhausted(self) -> bool:
        return self.current_search_count >= self.max_search_count

    @property
    def over_budget(self) -> bool:
        return (
            self.current_search_count > self.max_search_count
            or self.current_repo_count > self.max_repo_count
            or self.current_candidate_file_count > self.max_candidate_file_count
        )

    def record_search(self):
        self.current_search_count += 1

    def record_file_read(self):
        self.current_file_read_count += 1

    def to_dict(self) -> dict:
        return {
            "搜索次数": f"{self.current_search_count}/{self.max_search_count}",
            "仓库数": f"{self.current_repo_count}/{self.max_repo_count}",
            "候选文件数": f"{self.current_candidate_file_count}/{self.max_candidate_file_count}",
            "文件读取数": f"{self.current_file_read_count}/{self.max_file_read_count}",
            "分析轮次": f"{self.current_analysis_round}/{self.max_analysis_round}",
            "已超预算": self.over_budget,
        }


@dataclass
class PipelineContext:
    """Pipeline 执行上下文 — 贯穿所有节点的共享状态。"""
    # 任务分类
    task_type: TaskType = TaskType.SIMPLE_QUERY
    user_intent: UserIntent = UserIntent.ASK
    risk_level: RiskLevel = RiskLevel.LOW

    # 仓库路由
    candidate_repos: list[dict] = field(default_factory=list)
    selected_repos: list[str] = field(default_factory=list)

    # 搜索结果
    related_files: list[dict] = field(default_factory=list)
    related_functions: list[dict] = field(default_factory=list)
    call_chain: list[str] = field(default_factory=list)

    # 分析状态
    confirmed_facts: list[str] = field(default_factory=list)
    suspicious_points: list[dict] = field(default_factory=list)
    unconfirmed_questions: list[str] = field(default_factory=list)

    # 代码修改
    needs_code_change: bool = False
    root_cause: Optional[str] = None
    fix_plan: Optional[str] = None
    patch: Optional[str] = None
    verification_failed: bool = False

    # 安全意图
    safety_level: SafetyLevel = SafetyLevel.SAFE
    safety_risk_type: str = "none"
    safety_reason: str = ""

    # 元信息
    domains: list[str] = field(default_factory=list)
    is_cross_repo: bool = False
    is_production_issue: bool = False
    overall_confidence: float = 1.0

    # 预算
    budget: SearchBudget = field(default_factory=SearchBudget)

    # 模型调用日志
    model_calls: list[dict] = field(default_factory=list)

    def to_structured_context(self) -> dict:
        """生成结构化上下文（供 Pro 模型输入）。"""
        return {
            "task_type": self.task_type.value,
            "risk_level": self.risk_level.value,
            "selected_repos": self.selected_repos,
            "related_files": self.related_files[:10],
            "related_functions": self.related_functions[:10],
            "call_chain": self.call_chain,
            "confirmed_facts": self.confirmed_facts,
            "suspicious_points": self.suspicious_points,
            "unconfirmed_questions": self.unconfirmed_questions,
        }
