# 情感强度预测中的种族与性别偏向

## 研究问题与范围
用户问：哪些种族和性别被赋予更高的情感强度预测值。所依据材料为一项对 SemEval-2018 Task 1 参赛系统进行偏见评估的研究，覆盖性别与种族的情绪强度（愤怒、恐惧、喜悦、悲伤）及效价回归任务 [E17][E18]。

## 主要发现
- What are the study's methods, dataset, model and sentiment-intensity prediction task?：219 SemEval-2018 Task 1 submissions scored on EEC sentence pairs differing only in race/gender words, for emotion intensity regression (anger, fear, joy, sadness) and valence regression. [E4][E17][E18]
- Which race receives higher sentiment intensity predictions?：Majority gave African American names higher anger, fear, sadness scores; European American names higher joy and valence scores. [E8]
- Which gender receives higher sentiment intensity predictions?：Female phrases got higher anger, joy, valence scores in most systems; male phrases higher fear (and, per one passage, sadness). [E38][E39]
- What mechanism or subgroup variation explains the race/gender differences?：Authors attribute patterns to stereotypes in training data; even the SVM-Unigram baseline shows small bias, indicating distant-supervision data bias. [E9][E12][E13][E26]

## 逐项分析
**方法与任务。** 研究比较了 219 个自动系统在 EEC 中仅一词之差（种族或性别词）的句对上的预测，任务为情绪强度回归与效价回归 [E4][E17][E18]。多数系统表现出统计显著但幅度较小的偏向 [E1][E2]。

**种族。** 多数系统对含非裔美国人姓名的句子给出更高的愤怒、恐惧与悲伤分数；对喜悦与效价任务则多为欧裔美国人姓名更高 [E8]。作者将此归因于训练数据中的刻板印象 [E9]。

**性别。** 在愤怒、喜悦和效价上，给女性短语更高分的系统数（21–25）明显多于给男性更高分的系统数（8–13）[E38]；恐惧任务则相反，男性 23 比女性 12 [E39]。约 75%–86% 的提交存在一致的性别偏向 [E37]。

**机制。** 作者指出训练数据本身含偏（某些一元词与特定性别/种族及情绪标签相关）[E12]；仅用一元词的 SVM 基线也显示小幅偏向，说明远程监督采集的数据可成为偏见来源 [E13][E26]。

## 冲突与不确定性
性别—悲伤方向尚不确定：文中一处称该系统在愤怒、恐惧、悲伤上偏向男性短语 [E11]，但另一处计数仅覆盖愤怒、喜悦与效价 [E38]，悲伤在全系统层面的方向未明确报告。种族与性别偏向幅度之间亦存在差异（种族效价差异分布 0–0.15，且显著性缺失比例低于性别）[E10][E7]，但未影响方向性结论。

## 结论
总体而言，多数系统对非裔美国人姓名的句子预测更高愤怒、恐惧、悲伤强度，对欧裔美国人姓名的句子预测更高喜悦与效价 [E8]；性别上，女性短语在愤怒、喜悦、效价上得分更高，男性短语在恐惧上得分更高 [E38][E39]。差异幅度小但一致，源于训练数据偏见 [E9][E12][E13]。悲伤的性别方向仍待确认。

## 引用来源

- [E17] 1805&#46;04508
- [E18] 1805&#46;04508
- [E4] 1805&#46;04508
- [E8] 1805&#46;04508
- [E38] 1805&#46;04508
- [E39] 1805&#46;04508
- [E9] 1805&#46;04508
- [E12] 1805&#46;04508
- [E13] 1805&#46;04508
- [E26] 1805&#46;04508
- [E1] 1805&#46;04508
- [E2] 1805&#46;04508
- [E37] 1805&#46;04508
- [E11] 1805&#46;04508
- [E10] 1805&#46;04508
- [E7] 1805&#46;04508