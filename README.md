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
