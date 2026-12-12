; 相邻 block 交换写 r31 的 lane。未写的 lane 做 FMA 时必须从零开始。
        SREAD   r1, S_TID
        SREAD   r2, S_BID
        ADDI    r0, r1, 42
        ADDI    r3, r0, 3
        ADDI    r4, r1, 5
        XOR     r5, r1, r2
        ANDI    r5, r5, 1
        CMP.EQ  p0, r5, r0
        @p0     ADDI r31, r1, 17
        FMA     r31, r4, r3

; 每个线程一个不同地址，同一 bank 分轮读回。用独立的地址计算制造写口争用。
        SHLI    r6, r1, 4
        STS     [r6], r31
        SREAD   r8, S_BLOCK_DIM
        BAR
        LDS     r7, [r6]
        MUL     r9, r2, r8
        ADD     r9, r9, r1
        SHLI    r9, r9, 2
        ADDI    r9, r9, 256
        ADD     r10, r31, r7
        STG     [r9], r10
        EXIT
