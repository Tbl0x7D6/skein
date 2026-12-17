; R8 的 8×4 向量加。一个 block 分 4096 字，ARG0 是整批字数，ARG1 是本 CU 首块号。
; 本地 BID 选 BO 偏移。全局块号用来求尾块长度，所有完整轮都走 R7 的独占行循环。
        SREAD   r1, S_PTR_A
        SREAD   r2, S_PTR_B
        SREAD   r3, S_PTR_C
        SREAD   r4, S_ARG0
        SREAD   r5, S_BID
        SREAD   r6, S_ARG1
        ADD     r6, r6, r5
        SHLI    r6, r6, 12
        SUB     r4, r4, r6
        LI      r7, 4096
        CMP.LT  p0, r4, r7
        SEL     r4, r4, r7, p0
        ANDI    r9, r4, 63
        SUB     r4, r4, r9
        SHLI    r5, r5, 14
        SREAD   r12, S_WID
        SREAD   r13, S_LANEID
        SHLI    r12, r12, 4
        ADD     r12, r12, r13
        SHLI    r13, r12, 2
        ADD     r5, r5, r13
        BRZ     r4, tail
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
        ADDI    r5, r5, 256
        ADDI    r4, r4, -64
        BRNZ    r4, loop
tail:
        BRZ     r9, done
        ADDI    r13, r12, 8
        CMP.LT  p0, r12, r9
        CMP.LT  p1, r13, r9
        ADD     r8, r1, r5
        @p0     LDG r10, [r8]
        @p1     LDG r11, [r8+32]
        ADD     r8, r2, r5
        @p0     LDG r14, [r8]
        @p1     LDG r15, [r8+32]
        @p0     ADD r10, r10, r14
        @p1     ADD r11, r11, r15
        ADD     r8, r3, r5
        @p0     STG [r8], r10
        @p1     STG [r8+32], r11
done:
        EXIT
