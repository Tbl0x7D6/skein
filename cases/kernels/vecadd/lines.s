; R6 对照。用原向量加的 A、B、C，4 lane、16 或 32 线程，n = 1024。
; 每个 warp 每轮领一整行，四次 LDG 读全 B 后再写 C，避免同索引来回替换。
        SREAD   r1, S_PTR_A
        SREAD   r2, S_PTR_B
        SREAD   r3, S_PTR_C
        SREAD   r4, S_ARG0
        SREAD   r5, S_WID
        SHLI    r5, r5, 6
        SREAD   r6, S_LANEID
        SHLI    r6, r6, 2
        ADD     r5, r5, r6          ; 行首 + lane 内的字节偏移
        SREAD   r6, S_BLOCK_DIM
        SHLI    r6, r6, 2           ; 每轮完成 4 × blockDim 个元素
        SHLI    r7, r6, 2           ; 下一轮前进的字节数
loop:
        ADD     r8, r1, r5
        LDG     r10, [r8]
        LDG     r11, [r8+16]
        LDG     r12, [r8+32]
        LDG     r13, [r8+48]
        ADD     r8, r2, r5
        LDG     r14, [r8]
        LDG     r15, [r8+16]
        LDG     r16, [r8+32]
        LDG     r17, [r8+48]
        ADD     r10, r10, r14
        ADD     r11, r11, r15
        ADD     r12, r12, r16
        ADD     r13, r13, r17
        ADD     r8, r3, r5
        STG     [r8], r10
        STG     [r8+16], r11
        STG     [r8+32], r12
        STG     [r8+48], r13
        ADD     r5, r5, r7
        SUB     r4, r4, r6
        BRNZ    r4, loop
        EXIT
