; 16 线程。偶数 warp 读 global，奇数 warp 读 shared，两组都走 200 次相同的循环。
; warp 0/1 从各自地址空间的 0 开始，warp 2/3 从 16 KiB 开始。
; 每次前进 64 B，四个 lane 读连续四个字。用 r7 的逐 lane 校验和检查每轮数据。
        SREAD   r1, S_WID
        ANDI    r2, r1, 1
        ANDI    r3, r1, 2
        SHLI    r3, r3, 13
        SREAD   r4, S_LANEID
        SHLI    r4, r4, 2
        ADD     r3, r3, r4
        LI      r5, 200
        BRNZ    r2, shared_loop
global_loop:
        LDG     r6, [r3]
        ADDI    r3, r3, 64
        ADD     r7, r7, r6
        ADDI    r5, r5, -1
        BRNZ    r5, global_loop
        EXIT
shared_loop:
        LDS     r6, [r3]
        ADDI    r3, r3, 64
        ADD     r7, r7, r6
        ADDI    r5, r5, -1
        BRNZ    r5, shared_loop
        EXIT
