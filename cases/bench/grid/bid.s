; R8 每个 block 占两条 64 B 行。让主机能独立辨认 CU、本地 grid 和全局块号。
; 位域从高到低为 CU (1/2)、GRID (8 位)、BID (8 位)、ARG1 + BID (8 位)、TID (5 位)。
        SREAD   r1, S_PTR_C
        SREAD   r2, S_TID
        SREAD   r3, S_BID
        SREAD   r4, S_GRID
        SREAD   r5, S_ARG1
        SREAD   r6, S_ARG2
        SHLI    r7, r3, 5
        ADD     r7, r7, r2
        SHLI    r7, r7, 2
        ADD     r7, r7, r1
        ADD     r5, r5, r3
        SHLI    r6, r6, 29
        SHLI    r4, r4, 21
        SHLI    r3, r3, 13
        SHLI    r5, r5, 5
        OR      r6, r6, r4
        OR      r6, r6, r3
        OR      r6, r6, r5
        OR      r6, r6, r2
        STG     [r7], r6
        EXIT
