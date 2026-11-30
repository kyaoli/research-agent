# 为何 revert 掉的两个提交在再次合并 dev 后仍未回到 main

## 研究问题与范围
本地材料只有一条提问：两个本不该进入 main 的提交曾随 dev 合并进 main，随后被 revert；之后 dev 又有了新提交，再合并 dev 到 main，但这两个被 revert 的提交仍未出现在 main 中，提问者希望把它们带回 main [E1][E2]。范围限于 git-scm.com 上 git-revert 文档与《Git 工具-高级合并》中“撤销合并/还原提交”一节，不涉及具体仓库的提交导出。

## 主要发现
- Objective/scope: why reverting two commits on main (then more commits on dev, then merging dev into main) leaves the reversions not present in main：用户在 main 上 revert 了带两个不当提交的合并，dev 又新增提交后再次合并 dev→main，revert 效果未生效 [E1] [E2]
- What does git-revert documentation say about reverting merges and revert commits?：撤销合并后再次合并只引入被还原合并之后的修改，因此坏提交仍被排除 [E17] [E18] [E20] [E21] [E23]
- What does Git Tools - Advanced Merging say that explains this outcome (merge-base/HEAD, three-way merge with two commits)?：高级合并章节：revert -m 1 后 新提交与旧 HEAD 内容相同，再次合并仅引入对应提交之后的修改 [E17] [E18] [E20] [E21] [E23]
- How does merging interact with the reverted commits when the revert commit itself is not on the merged branch?：revert 生成新提交而非删除历史；因倒回记录在 main 上，dev 后新增内容只会按“还原之后的新变更”引入 [E13] [E21] [E23]

## 逐项分析
**1. revert 做了什么。** `git revert` 会针对目标提交引入的补丁做反向应用，并“记录为新的提交”，它不删除历史 [E13]；附录把它概括为“逆向的 cherry-pick” [E3]，并注明撤销合并提交要用这一命令 [E4]。

**2. 撤销合并提交的特殊规则。** 合并有两个父提交，通常无法直接 revert，必须用 `-m parent-number/--mainline` 指明保留哪一侧为主线 [E5][E6]。教程中的做法是 `git revert -m 1 HEAD`，其中 `-m 1` 表示保留原 HEAD（父 #1），撤销父 #2 引入的全部改动 [E17][E18]。

**3. 为什么再次合并没有带回改动。** 教程指出，还原后的新提交 `^M` 与 C6 内容完全一致，相当于“合并从未发生”，只是本应合并的提交仍在 HEAD 历史里；此时再执行 `git merge topic` 会显示 `Already up-to-date.` [E20]。更关键的一句是：若在 topic 上继续工作后再次合并，Git **只会引入被还原的那个合并之后的修改** [E21]。git-revert 文档同样说明，撤销合并等于声明永不想要该合并带来的树内容，后续合并只引入不是被撤销合并祖先的提交所带来的树变动 [E7]。这正是本情形：revert 提交在 main 上，dev 分支本身并不知道“撤销”这件事，因此重新合并只补进 dev 的新提交，被撤销的两个旧提交仍被视作已纳入过而跳过。

**4. 如何把它们带回 main。** 教程给出的办法是“撤销还原”那个还原提交，再重新合并：`git revert ^M`（生成 `Revert "Revert "Merge branch 'topic'"""`），然后 `git merge topic` [E23]。对应到你的情况，可先用 `git revert <第一个revert提交>` 恢复内容，再视需要重新合并 dev；若两个提交是分开 revert 的，逐个 revert 对应提交更直观。

## 冲突与不确定性
文档与教程对机制描述一致（[E7] 与 [E21]），无相互矛盾。未决点：未取得你仓库的实际图，无法确认当初是撤销整个合并还是分别 revert 两个提交、dev 的新提交是否改动了同一文件；因此 `git revert ^M` 之后是否产生冲突、是否需要手工取舍无法确定。上述“带回”步骤是由教程示例推导，文档未专门针对“两个独立提交被分别 revert”的情形给出命令。

## 结论
这不是合并失败：Git 把被撤销的合并及其中的提交视为已在 main 的历史中，再次合并 dev 只会带入被还原合并之后的新改动 [E21][E7]。若确实要恢复这两个提交，应在 main 上先撤销那次 revert 提交（`git revert <revert提交>`），再重新合并 dev [E23]。

## 引用来源

- [E1] so&#45;68911641
- [E2] so&#45;68911641
- [E17] 7&#46;8 Git 工具 &#45; 高级合并
- [E18] 7&#46;8 Git 工具 &#45; 高级合并
- [E20] 7&#46;8 Git 工具 &#45; 高级合并
- [E21] 7&#46;8 Git 工具 &#45; 高级合并
- [E23] 7&#46;8 Git 工具 &#45; 高级合并
- [E13] Git &#45; git&#45;revert Documentation
- [E3] A3&#46;8 附录 C&#58; Git 命令 &#45; 补丁
- [E4] A3&#46;8 附录 C&#58; Git 命令 &#45; 补丁
- [E5] Git &#45; git&#45;revert Documentation
- [E6] Git &#45; git&#45;revert Documentation
- [E7] Git &#45; git&#45;revert Documentation