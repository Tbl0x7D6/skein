; 8 lane 版的独立行向量加。每 warp 仍领 64 B，两次 LDG 读全 B 后才写 C。
; 要求 n 是每轮总元素数 2 × BLOCK_DIM 的整数倍。
        SREAD   r1, S_PTR_A
        SREAD   r2, S_PTR_B
        SREAD   r3, S_PTR_C
        SREAD   r4, S_ARG0
        SREAD   r5, S_WID
        SHLI    r5, r5, 6
        SREAD   r6, S_LANEID
        SHLI    r6, r6, 2
        ADD     r5, r5, r6
        SREAD   r6, S_BLOCK_DIM
        SHLI    r6, r6, 1
        SHLI    r7, r6, 2
loop:
        ADD     r8, r1, r5
        LDG     r10, [r8]
        LDG     r11, [r8+32]
        ADD     r8, r2, r5
        LDG     r14, [r8]
        LDG     r15, [r8+32]
        ADD     r10, r10, r14
        ADD     r11, r11, r15
        ADD     r8, r3, r5
        STG     [r8], r10
        STG     [r8+32], r11
        ADD     r5, r5, r7
        SUB     r4, r4, r6
        BRNZ    r4, loop
        EXIT
