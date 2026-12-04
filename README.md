# pairwise-grid-photo-sort

## 领域

应用开发

## 主题

九宫格图片拖拽排序

## 说明

占位按插入索引、多选按整组移动、顺序按服务端回写。

## 目录

- `web/__init__.py`
- `web/gridsort.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_gridsort.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
