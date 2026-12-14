; 两个 warp 共用屏障。W0 发起冷缺失，W1 的三次 LDS 各需四轮。
; 独立的 ADDI 会和本 warp 的访存返回争用写口。改变 AXI 延迟可让两路同时返回。
        SREAD   r1, S_WID
        SREAD   r2, S_LANEID
        SHLI    r3, r2, 2
        BRNZ    r1, shared

        LDG     r4, [r3]
        ADDI    r7, r7, 1
        ADDI    r7, r7, 1
        ADDI    r7, r7, 1
        ADDI    r7, r7, 1
        ADDI    r7, r7, 1
        ADDI    r7, r7, 1
        BAR
        ADD     r8, r4, r7
        EXIT
shared:
        SHLI    r6, r2, 4
        LDS     r4, [r6]
        ADDI    r7, r7, 1
        LDS     r9, [r6+4]
        ADDI    r7, r7, 1
        LDS     r10, [r6+8]
        ADDI    r7, r7, 1
        BAR
        ADD     r8, r4, r7
        EXIT
