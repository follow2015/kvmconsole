"""分段错误码（设计稿 6.1）与业务异常。"""

from __future__ import annotations

from typing import Any


class BizError(Exception):
    def __init__(self, code: int, message: str, data: Any = None, http_status: int = 200):
        self.code = code
        self.message = message
        self.data = data
        self.http_status = http_status
        super().__init__(message)


TOKEN_EXPIRED = (1001, "token 已过期")
TOKEN_INVALID = (1002, "token 无效")
NO_PERMISSION = (1003, "无权限")
TENANT_FORBIDDEN = (1004, "越权访问其他租户资源")

PARAM_MISSING = (2001, "参数缺失")
PARAM_INVALID = (2002, "参数格式错误")
IDEMPOTENCY_CONFLICT = (2003, "幂等键冲突")

INSTANCE_NOT_FOUND = (3001, "实例不存在")
INVALID_STATE = (3002, "状态不允许该操作")
BACKUP_NOT_FOUND = (3005, "备份不存在")
SNAPSHOT_NOT_FOUND = (3006, "快照不存在")
IP_POOL_NOT_FOUND = (3007, "IP 地址池不存在")
IP_ADDRESS_NOT_FOUND = (3008, "IP 地址不存在")
IP_EXHAUSTED = (3009, "地址池无可用 IP")
SECURITY_GROUP_NOT_FOUND = (3010, "安全组不存在")
ALERT_RULE_NOT_FOUND = (3011, "告警规则不存在")
VOLUME_NOT_FOUND = (3012, "云硬盘不存在")
SSH_KEY_NOT_FOUND = (3013, "SSH 公钥不存在")
CONFIG_LOCK_CONFLICT = (3014, "配置变更冲突：实例正在变更中，请稍后重试")
IMAGE_NOT_FOUND = (3015, "镜像不存在")
NODE_NOT_FOUND = (3016, "目标节点不存在")
OPERATION_NOT_FOUND = (3017, "操作不存在")
IMAGE_NAME_CONFLICT = (3018, "镜像名称已存在")
IMAGE_INVALID = (3019, "镜像内容或来源不合法")
IMAGE_HASH_MISMATCH = (3020, "镜像哈希校验失败")
IMAGE_STORE_ERROR = (3021, "镜像存储不可用")
IMAGE_NOT_USABLE = (3025, "镜像不可用于创建实例")
IMAGE_NOT_SYNCED = (3026, "镜像尚未同步到有容量的节点")
IMAGE_IN_USE = (3027, "镜像仍被实例使用")

INSUFFICIENT_BALANCE = (5001, "余额不足")
BILL_GENERATE_FAILED = (5002, "账单生成失败")

TASK_FAILED = (4001, "任务失败")
NO_NODE_AVAILABLE = (4002, "无可用节点")
PRECONDITION_FAILED = (4004, "前置状态不满足")
UNSUPPORTED_OPERATION = (4006, "当前实例类型不支持该操作")

INTERNAL_ERROR = (9999, "未知错误")
REPLICA_BUSY = (3022, "镜像副本正在操作，请稍后重试")
