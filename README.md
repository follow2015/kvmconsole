# KVM Console

[![ci](https://github.com/follow2015/kvmconsole/actions/workflows/ci.yml/badge.svg)](https://github.com/follow2015/kvmconsole/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

KVM 云主机管理系统的绿地重写工程：控制面、节点 Agent、备份恢复与网络执行层。

> 当前处于早期实施阶段。设计稿与阶段门证据保留在开发仓，公开仓不发布 md 文档（本文件除外）；本文只描述项目定位与可运行部分，不宣称产品功能已完整交付。

## 定位

- **控制面**：Python / FastAPI，PostgreSQL 作为唯一状态源，多租户强制 RLS。
- **节点 Agent**：Go + libvirt cgo + 类型化 protobuf，经 mTLS 与控制面通信。
- **任务模型**：声明式期望态 + 一次性 Operation，`SKIP LOCKED` + `LISTEN/NOTIFY` 派发；一期不引入 Redis / RabbitMQ / Celery。
- **虚拟化**：KVM + QEMU-KVM ≥ 11.1.3、libvirt ≥ 12.0.0，virtio / nftables / tc + IFB。
- **存储**：一期为本地 qcow2 与挂载文件系统（含 NFS），备份按故障域标注，不做同步复制。

## 仓库结构

| 路径 | 说明 |
| --- | --- |
| `backend/` | 控制面代码、Alembic 迁移、工程门禁 |
| `scripts/` | 发布链路工具：部署仓同步、注释剥离、凭证扫描、版本校验 |
| `tools/env/` | 环境自举脚本（国内镜像源） |

设计、评审与证据类 md 文档只在开发仓维护，不随本仓发布；本仓唯一对外 md 是这份 README。

## 开发

```bash
make -C backend check-all       # 完整门禁（需 Python 3.14）
make -C backend migrate seed    # 空库迁移与 seed
python scripts/scan-secrets.py --stdin   # 扫描 tag 注释 / 任意文本
python scripts/check_release_tag.py --tag v0.1.0
```

真实 PostgreSQL 门禁见 `backend/scripts/check_db_remote.sh`：使用一次性临时库与 NOBYPASSRLS 角色，不触碰任何现有数据库。

## 发布

`scripts/sync_to_deploy.py` 从主仓 HEAD 取快照，按白名单物化、剥注释、脱敏、扫密后才写入部署仓；默认不推送，加 `--push` 才推。公开历史不可改写，因此 commit 信息、作者身份与已有历史都会过同一道闸门。

## 状态

阶段性 spike 的结论与未验边界记录在开发仓的证据文档里，不在本仓发布。设计阶段门未全部关闭前，不把工具存在或预检通过当成阶段门通过。
