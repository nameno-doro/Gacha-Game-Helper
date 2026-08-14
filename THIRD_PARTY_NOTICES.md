# 第三方依赖与许可

本项目自身代码以根目录 [LICENSE](LICENSE) 中的 GNU GPL v3 或更高版本发布。
本文件列出项目直接依赖的主要第三方组件及其许可。依赖通过 `requirements.txt`
安装，未将这些组件的源代码复制进本仓库。

## 直接依赖

| 组件 | 版本约束 | 许可证 | 上游 |
|---|---:|---|---|
| PySide6 | `6.9.1` | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only；另有 Qt 商业许可 | [Qt for Python](https://doc.qt.io/qtforpython-6/) |
| PySide6-Fluent-Widgets | `1.8.3` | 非商业使用 GPLv3；商业使用需上游商业许可 | [zhiyiYo/PyQt-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets) |
| bilibili-api-python | `17.4.2` | GPL-3.0-or-later | [Nemo2011/bilibili-api](https://github.com/Nemo2011/bilibili-api) |
| pystray | `>=0.19` | LGPL-3.0-or-later | [boppreh/pystray](https://github.com/moses-palmer/pystray) |
| Pillow | `>=10` | MIT-CMU（具体版本随发行包附带的许可文件为准） | [python-pillow/Pillow](https://github.com/python-pillow/Pillow) |
| py7zr | `>=0.20` | LGPL-2.1-or-later | [miurahr/py7zr](https://github.com/miurahr/py7zr) |

## 分发说明

- `bilibili-api-python` 和 `PySide6-Fluent-Widgets` 是程序运行路径中的直接依赖，因此本项目采用 GPL-3.0-or-later，不应改标为 MIT、Apache-2.0 或 BSD 等宽松许可证。
- `PySide6-Fluent-Widgets` 上游说明：非商业使用按 GPLv3，商业使用需要购买商业许可。商业发布前请单独取得该许可，或替换该依赖。
- PySide6、Qt 及其附带组件包含各自的第三方许可和版权声明。发布打包版时，应保留依赖发行包中的 `LICENSE`、`licenses/` 或 `NOTICES` 文件，并在“关于/许可”位置提供查看入口。
- 本仓库没有捆绑游戏脚本、`auto_mobilegame/`、用户配置或依赖安装目录。以后导入或上传外部游戏脚本时，必须按每个上游项目的许可证单独审查，不能由本项目许可证代替。
- 项目图标由项目作者自行生成，不包含外部素材授权要求。

## 许可证来源

- [GNU GPL v3](https://www.gnu.org/licenses/gpl-3.0.html)
- [Qt for Python licensing](https://doc.qt.io/qtforpython-6/overviews/qtdoc-lgpl.html)
- [PySide6-Fluent-Widgets 1.8.3 license information](https://pypi.org/project/PySide6-Fluent-Widgets/1.8.3/)
- [bilibili-api-python license information](https://pypi.org/project/bilibili-api-python/)
- [pystray license information](https://pypi.org/project/pystray/)
- [py7zr license information](https://pypi.org/project/py7zr/)
- [Pillow license information](https://pypi.org/project/pillow/)

依赖版本或发行方式变化时，请重新核对上游许可证和传递依赖，并更新本文件。
