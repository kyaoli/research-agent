# 为何 main 上被 revert 的两个提交在后续 merge dev 后又“消失”了

## 研究问题与范围
用户描述的场景是：dev 上的两个提交误合入 main 后被 revert；之后 dev 又有新提交，再把 dev 合并到 main 时，这两个被 revert 的提交仍未出现在 main 中。本报告只依据 https://git-scm.com/docs/git-revert 与 https://git-scm.com/book/en/v2/Git-Tools-Advanced-Merging（实际读取中文版“高级合并”页与“附录 C”的官方翻译页）解释机制，不涉及具体仓库历史。

## 主要发现
- 为何 main 上行的 revert 提交在后续 merge dev 到 main 后不生效：revert 后的合并提交与合并前内容相同，旧主题仍可追溯到，但再次合并只引入被还原合并之后的修改，故两个提交不回来 [E5][E6][E10]
- merge 如何以两方/三方合并选择内容，与 cherry-pick 不同：merge 不重放原提交，只按分支当前树与三方基数计算差异；已被 revert 抵消的改动不属于新差异 [E11][E3][E6]
- git revert 的语义与后续反向 revert 的作用：git revert 本质是逆向 cherry-pick，新建提交施加被指向提交改动的相反变更；还原合并需 -m 1 指定保留的主线父提交 [E11][E3]
- 如何诊断与修复：识别缺回改动、重新 revert/revert the revert：官方推荐先 git revert <revert提交> 撤销还原，再 git merge dev，使 M 与 ^M 抵消后合并入原改动 [E8][E10]

## 逐项分析
**1. 机制本身。** `git revert` 是“逆向的 cherry-pick”：它新建一个提交，把目标提交所引入的改动以完全相反的方式应用，从而抵消该改动 [E11]。对合并提交执行还原时，`-m 1` 指明“mainline”即要保留的父提交；在 `git merge topic` 产生的合并中，第一父是原 HEAD，第二父是被并入的分支，因此 `-m 1` 表示撤销父 #2 引入的全部内容、保留父 #1 的一切 [E3]。

**2. 为什么再次 merge 不把它带回来。** 执行 `git revert -m 1` 后，新提交 ^M 的内容与合并前完全一致，效果如同合并从未发生，只是“尚未合并”的提交仍在 HEAD 历史中 [E5]。此时再执行 `git merge topic` 会得到 “Already up-to-date”，因为 topic 里没有任何内容不能从 master 追溯到达 [E5][E6]。更关键的是，若在 topic 上继续做新工作后再次合并，Git 只会引入被还原的合并**之后**的修改 [E6]。这正是用户遇到的情况：dev 后来的新提交正常进来了，但之前被 revert 掉的两个提交没有。

**3. 与 cherry-pick 的差别。** merge 依据三方合并的基数与两侧当前树计算差异，而不是像 cherry-pick 那样逐个重放提交 [E3][E6]；被 revert 抵消掉的改动在 dev 当前树里并不构成相对 main 的新增差异，所以不会被选中 [E6][E11]。

**4. 修复。** 官方给出的最佳方式是“撤销还原原始合并”：先 `git revert ^M`（生成 `Revert "Revert "Merge branch 'topic'"""`），再 `git merge topic`；这样 M 与 ^M 相互抵消，原先被还原的改动随之并入，随后的合并也能正常带入旧改动 [E8][E10]。

## 冲突与不确定性
本地资料与 git-scm.com 官方文档在机制解释上没有冲突：本地仅描述了症状与诉求 [E1][E2]，官方文档解释了原因与修复方式。需要注意的是，用户的实际历史是“两个普通提交被 revert”而非“一次合并被 revert”，文档中的 `^M` 与 `git merge topic` 示例针对合并型 revert，直接照搬时应对应到那两个 revert 提交上；此外 `git revert` 的参数细节页（git-revert 手册）本次仅通过搜索片段见到，未成功取得正文，故本报告不引用其具体选项说明。日期方面，所读页面未标注源文发布日期，无法据此判断版本时效。

## 结论
这是 merge 的正常行为而非丢失提交：revert 提交已成为 main 历史的一部分，后续合并只会带入该 revert 之后 dev 上的新改动 [E5][E6]。要让那两个提交重新进入 main，应显式撤销对应的 revert（`git revert <revert 提交>`，必要时对合并提交用 `-m 1`），然后再合并 dev，使原改动与还原互相抵消后被重新引入 [E8][E10][E3]。

## 引用来源

- [E5] 7&#46;8 Git 工具 &#45; 高级合并
- [E6] 7&#46;8 Git 工具 &#45; 高级合并
- [E10] 7&#46;8 Git 工具 &#45; 高级合并
- [E11] A3&#46;8 Bijlage C&#58; Git Commando&#8217;s &#45; Patchen
- [E3] 7&#46;8 Git 工具 &#45; 高级合并
- [E8] 7&#46;8 Git 工具 &#45; 高级合并
- [E1] so&#45;68911641
- [E2] so&#45;68911641