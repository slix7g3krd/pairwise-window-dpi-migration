# pairwise-window-dpi-migration

## 领域

应用开发

## 主题

多屏迁移的缩放比重排与窗口还原

## 说明

窗口按缩放比感知重排、位置按相对锚点保存、交换链按屏幕复用。

## 目录

- `desktop/__init__.py`
- `desktop/dpimigrate.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_dpimigrate.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。

## 实现与自检

`desktop/dpimigrate.py` 为纯 Python（无第三方依赖）的确定性多屏迁移仿真，
六个修复原语与题目六条要求一一对应：

| 缺陷 | 入口 | 关键不变量 |
| --- | --- | --- |
| 拖到 4K 副屏仍按 100% 渲染、界面缩小一半 | `dpm_dpi_relayout` | 物理像素 = 逻辑 DIP × 目标屏 scale；字号/图标/间距按 scale 放大；跨屏按工作区锚点映射逻辑矩形 |
| 停靠后副屏分辨率变化不重停靠、窗口半在屏外 | `dpm_dock_workarea` | 停靠矩形恒由当前 `workarea` 推导；`MONITOR_MODE_CHANGED` 联动 `recompute_docks`，重算后完全在工作区内 |
| 位置按物理像素写盘、换屏还原到不存在坐标 | `dpm_anchor_save` | 持久化「显示器稳定 id + 相对工作区原点的分数锚点」（`dpm-anchor-layout/v1`），并附旧物理像素文档对照；支持 JSON 落盘/载入 |
| 共享渲染上下文跨缩放比迁移、字体缓存不重建、发虚 | `dpm_font_cache` | 字体缓存按 scale 分键；scale 变化按键失效并重建字形图集；其它 scale 屏上窗口继续命中各自缓存 |
| 跨屏拖动每帧重建交换链、掉帧 | `dpm_swapchain_reuse` | 交换链按 `monitor_id`（+scale+像素尺寸代次）入池复用；90 帧往返仅 2 次建链、88 次复用，第二次拖动零新建；附每帧重建的朴素对照 |
| 换显示器后还原到失效坐标 | `dpm_restore_visible` | 锚点解析缺失显示器时重映射主显；`correct_visibility` 做夹取/平移/级联/适配，保证还原后完全可见 |

九个生命周期入口：`load_dpimigrate`（幂等引导/路径载入）、`build_dpimigrate`
（构建世界与能力清单）、`render_dpimigrate`（缩放感知渲染通路）、
`validate_dpimigrate`（六项不变量 + 坏配置拒绝）、`metrics_dpimigrate`
（六项需求达成指标）、`audit_dpimigrate`（追加式单调事件审计）、
`fallback_dpimigrate`（断屏/非法缩放/工作区过小/设备丢失四类降级）、
`determinism_dpimigrate`（双世界同脚本快照零差异）、
`replay_dpimigrate`（命令脚本重放）。

调用约定：所有入口接受统一契约 `fn(1)`，返回内置确定性场景的富 dict
（含 `ok` 与可断言字段）；也接受世界 dict / 配置 dict / `(world, ...)`
有状态调用，并暴露 `make_world`、`create_world`、`reset_worlds` 等工具。

自检：

```bash
python -m pytest -q                 # 15 契约 + tests/test_scenarios.py 场景回归，全部通过
python3 -I verify_behaviors.py      # 117 条行为断言（含精确数值回归），退出码 0
```
