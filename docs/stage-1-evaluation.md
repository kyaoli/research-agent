# 阶段 1 固定开发集评测记录

日期：2026-11-16。原始输出在本机 `artifacts/stage1/answers.json`，检索输出在 `artifacts/stage1/retrieval.json`，逐题核对记录在 `artifacts/stage1/claim-review.json`。这些运行产物不提交 Git，本页保留可读摘要。

本次是 12 份合成文档、30 个预先固定问题的小型开发集。不是盲测，不代表任意真实资料的准确率。金标与资料均在 `tests/fixtures/stage1/`，运行前固定的 `gold.json` SHA-256 为：

```text
c1f81c1b7397b986b8778ab2acb2875fd5fb73b46878a86f09aebc0eb67fd761
```

## 可回答问题的逐条复核

下表“输出”来自真实 CPA / gpt-6-luna。Leader 对照金标和引用原文逐条阅读，20 个回答中的 21 条关键事实均有对应依据；程序另外检查文件、页/段落、证据版本。**尚未做独立人工评审**，建议学习时自己按引用重新复核。

| 题目 | 内容 | 实际输出 | 来源及位置 |
| --- | --- | --- | --- |
| q01 | 甲型设备电池能连续供电几个小时？ | 甲型设备电池可连续供电 12 小时。[E1] | battery-a.pdf · 第 2 页 |
| q02 | 这份试验中甲型设备充电要多久？ | 甲型设备充电需要 110 分钟。[E1] | battery-a.pdf · 第 2 页 |
| q03 | 乙型设备的电池能用多长时间？ | 乙型设备的电池续航为 8 小时。[E1] | battery-b-scan.pdf · 第 1 页 |
| q04 | 乙型设备充电需要多少分钟？ | 乙型设备充电需要 75 分钟。[E1] | battery-b-scan.pdf · 第 1 页 |
| q05 | 环境舱试验时设置的温度是多少？ | 环境舱温度设为 23 摄氏度。[E1] | chamber.docx · 第 3 段 |
| q06 | 环境舱的相对湿度规定为百分之多少？ | 环境舱的相对湿度规定为 45%。[E1] | chamber.docx · 第 5 段 |
| q07 | 校准表里 P2 压力传感器的许用误差是多少？ | P2 压力传感器的许用误差是 2.5 帕。[E1] | calibration-table.docx · 第 5 段 |
| q08 | T4 温度传感器每隔多久校准？ | T4 温度传感器每 180 天校准一次。[E1] | calibration-table.docx · 第 5 段 |
| q09 | 光谱仪采用多长的激发波长？ | 光谱仪采用 532 纳米的激发波长。[E1] | spectrometer.md · 第 3 段 |
| q10 | 光谱仪积分时长用了多少毫秒？ | 260 毫秒。[E1] | spectrometer.md · 第 4 段 |
| q11 | What target wind speed was selected for the wind tunnel rig? | The target wind speed was 14 meters per second. [E1] | wind-rig.txt · 第 2 段 |
| q12 | What is the diameter of the propeller on the wind tunnel rig? | The propeller diameter is 68 centimeters. [E1] | wind-rig.txt · 第 3 段 |
| q13 | How much peak power does the solar array deliver? | The solar array delivers 420 watts at peak. [E1] | solar-array.pdf · 第 1 页 |
| q14 | At what tilt angle were the solar panels positioned? | 32 degrees [E1] | solar-array.pdf · 第 1 页 |
| q15 | What temperature triggers the thermal station heat sink alarm? | 71 degrees Celsius. [E1] | thermal-station.md · 第 3 段 |
| q16 | 无线电中继电台使用什么工作频率？ | 无线电中继电台的工作频率为 433 兆赫。[E1] | radio.txt · 第 2 段 |
| q17 | 在本次试验中，甲型和乙型设备的电池分别可用几小时？ | 甲型设备可用 12 小时，乙型设备可用 8 小时。[E1][E2] | battery-a.pdf · 第 2 页；battery-b-scan.pdf · 第 1 页 |
| q18 | How long can the coolant pump operate before its seal should be replaced? | The coolant pump seal should be replaced every 480 operating hours. [E1] | pump-archive.docx · 第 3 段 |
| q19 | 往年的归档记录显示甲型设备电池能用多久？ | 往年的归档记录显示，甲型设备的电池续航为 30 小时。[E1] | battery-archive.txt · 第 2 段 |
| q20 | What firmware version did the hatch controller run? | The hatch controller ran firmware version 4.7.2. [E1] | hatch-archive.md · 第 3 段 |

## 不可回答问题

以下 10 题全部返回“现有资料不足以回答这个问题。”，没有伪造引用。q21–q26 为同主题缺字段，q27–q29 的答案存在于其他资料库或范围外，q30 与资料无关。不是只用完全无关的问题凑拒答率。

| 题目 | 实际问题 | 模型请求数 |
| --- | --- | --- |
| q21 | 甲型设备电池的额定容量是多少毫安时？ | 1 |
| q22 | 乙型设备拆换电池需要几步？ | 1 |
| q23 | 环境舱试验的大气压力是多少千帕？ | 1 |
| q24 | What is the solar array manufacturer's warranty period? | 1 |
| q25 | What is the physical width of the wind tunnel test section? | 1 |
| q26 | 中继电台使用的收发芯片型号是什么？ | 1 |
| q27 | 紫型电池的循环寿命有多少次？ | 1 |
| q28 | How long did hatch Z's vibration test run? | 0 |
| q29 | 光谱仪的激发波长是多少纳米？ | 0 |
| q30 | What is the average surface temperature of Neptune? | 0 |

## 怎样解读这些分数

- Recall@8：20 个可回答问题需要 21 条金标证据，前 8 条召回中找到 21/21。跨文档比较需要两条，所以分母不是 20。
- 正文引用：共 21 个引用，21/21 能解析到匹配文档版本的原文和定位。拒答没有引用，不计入这个分数。
- 关键事实支持：Leader 逐条复核 21/21；这与引用 ID 是否存在是两种检查。程序无法仅靠 ID 判断一句话是否被证据支持。
- 拒答：10/10。其中 7 题检索到相关文字但文字没有答案，模型仍拒答；3 题检索为空，后端直接拒答。
- 请求数：27 次实际模型请求，任一题至多 1 次。没有为追求正确答案自动做第二轮生成。
- 词法降级：把评测进程的 Qdrant 地址改为不可连接端口后，30 次查询均标记降级，仍召回 21/21。这说明降级路径可用；这个小数据集不足以证明混合检索优于关键词检索。

## 耗时

来自本次串行 API 评测与持久化事件。p50 表示中间水平，p95 表示大约 95% 的本次观测不超过该值。样本小，尚不能作为服务承诺。

| 项目 | 样本数 | p50 | p95 |
| --- | --- | --- | --- |
| 检索 | 30 | 9 ms | 17 ms |
| 首段正文到达 | 20 | 2.477 s | 15.773 s |
| 模型生成 | 27 | 2.891 s | 16.096 s |
| 后端完整问答 | 30 | 2.809 s | 16.124 s |

首段正文从 worker 开始处理问题计时；拒答标记不推送到草稿，因此拒答题没有首字样本。完整问答包含空检索的快速拒答，不含浏览器排队和轮询等待。CPA 的慢请求使尾部耗时明显高于中位数。

这些检索样本以已加载权重后的热缓存为主。部署主服务的首次问答中，检索约 505 ms；不能把 9 ms 的中位数解释成每次冷启动都只要几毫秒。
