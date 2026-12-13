; 单 warp 共 16 条，按执行前的 M 和门控计算活跃 lane。
; 前四条 4×4，接下来四条 4×2。lane 0、1 写同一 bank 的两个字。
        SREAD   r1, S_LANEID
        LI      r2, 2
        CMP.LT  p0, r1, r2
        SHLI    r3, r1, 4
        @p0     STS [r3], r2
        @p0     LDS r4, [r3]
        @p0     FMA r5, r4, r2
        @!p0    FMA r5, r2, r2

; 后八条分别贡献 4、4、2、0、0、0、2、4。p1 全假，SEL 仍有两个活跃 lane。
        MSAVE   r6
        MAND.PM r7, r6, p0
        SEL     r8, r1, r2, p1
        @!p0    FMA r5, r2, r2
        @p1     STS [r3], r0
        @p1     LDS r4, [r3]
        MREST   r6
        EXIT
