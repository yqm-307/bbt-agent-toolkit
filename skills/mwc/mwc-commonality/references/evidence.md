# 五步的依据

每一步只列直接支撑的来源，均在 2026-12-02 打开核对过。证据大多来自别的领域（人类学习实验、概念建模、程序合成基准）；把它们组合成这五步，是作者的推断，没有研究直接检验过这个组合。

## 第 1–2 步：多实例并排比较，逐项对应

- Gick & Holyoak 1983，Schema Induction and Analogical Transfer。只给一个类比源时，要求总结原理或画图，通常诱发不出图式；给两个类比源并要求描述相似处，图式常常作为顺带产物被归纳出来，而且图式质量能预测后续迁移。<https://reasoninglab.psych.ucla.edu/wp-content/uploads/sites/273/2021/04/Gick_Holyoak1983_SchemaInduction.pdf>
- Gentner 1983，Structure-Mapping。类比时从源域搬到目标域的是对象之间的关系，不是对象的属性；有高阶关系时，成体系的关系优先保留。<https://groups.psych.northwestern.edu/gentner/papers/Gentner83.2b.pdf>
- Gentner, Loewenstein & Thompson 2003。并排比较两个案例，明显好于分开学习这两个案例。<https://groups.psych.northwestern.edu/gentner/papers/GentnerLoewensteinThompson03.pdf>
- Kurtz, Miao & Gentner 2001。比较能帮人看清共同的因果结构，但只有比较做得足够细时才有效（原文 "only when the comparison is intensive"）。<https://groups.psych.northwestern.edu/gentner/newpdfpapers/KurtzMiaoGentner01.pdf>
- Snelting & Tip 1998。把类层次和任意多个使用它的程序放在一起分析，从使用方的实际访问推出类层次。<https://www.franktip.org/pubs/fse1998.pdf>

## 第 3 步：本体标签

- Guarino & Welty，OntoClean。用身份、统一性、刚性、依赖四个元性质检查分类关系。<https://www.loa-cnr.it/Papers/GuarinoWeltyOntoCleanv3.pdf>
- OntoUML 规范，讲刚性、阶段（phase）和关系体（relator）。
  - <https://ontouml.readthedocs.io/en/latest/theory/rigidity.html>
  - <https://ontouml.readthedocs.io/en/latest/classes/sortals/phase/index.html>
  - <https://ontouml.readthedocs.io/en/latest/classes/sortals/relator/index.html>
- Arp, Smith & Spear 2015，BFO：区分持续物（continuant）和事件（occurrent）。<http://ontology.buffalo.edu/smith/bfo-book.pdf>
- Verdonck 等 2019。本体驱动的概念建模在领域里较难的部分有优势，两种方法的投入没有显著差异。所以本步只在对不上的概念上用。<https://dl.acm.org/doi/10.1016/j.is.2018.11.009>

## 第 4 步：共性/可变性、值域、绑定时间

- Coplien, Hoffman & Weiss 1998，SCV 分析的五步：定范围；找出共性和可变性；给每个可变点定界；利用共性；容纳可变性。文中称 FAST 已用于 25 个以上的领域。<https://www.dre.vanderbilt.edu/~schmidt/PDF/Commonality_Variability.pdf>
- Parnas 1972。按「哪些设计决定可能会变」划分模块，并逐个变化去看要改哪些模块。<https://wstomv.win.tue.nl/edu/2ip30/references/criteria_for_modularization.pdf>
- Kang 等 1990，FODA。把特征分成必选、可选、互斥三种。<https://sei.cmu.edu/documents/1011/1990_005_001_15872.pdf>

## 第 5 步：回代、验证、淘汰

- Lewis & Mitchell 2024。把类比题换成大概率没在训练数据里见过的反事实版本后，人的成绩保持在高位，GPT 模型的成绩大幅下滑。<https://arxiv.org/abs/2402.08955>
- Stitch（Bowers 等 2023）。在搜索每一步，都拿部分构造的抽象和全部训练程序做语法比较，用来收窄搜索、导向能覆盖最多共享结构的抽象。<https://arxiv.org/html/2211.16605v2>
- LILO（Grand 等 2024）。给抽象自动命名、写文档，帮助后续使用。<https://arxiv.org/html/2310.19791>
- ReGAL（Stengel-Eskin 等 2024）。通过重构程序、验证、纠正和删除，反复打磨抽象；过于具体或不正确的会被改进或删掉。<https://arxiv.org/html/2401.16467v1>
- Tonella 2001。把概念分析用于模块重构，用多个指标比较候选方案，覆盖 10 个公开程序和 10 个工业程序。<https://www.sdml.cs.kent.edu/library/Tonella01.pdf>
