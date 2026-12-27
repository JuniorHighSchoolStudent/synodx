"""Layer 3 物理子包：事务持久化、epoch 租约围栏、WAL 恢复与锁安全账本。"""

LAYER_RANK = 3
LAYER_ID = "3_store_fencing_and_wal"

__all__ = ("LAYER_RANK", "LAYER_ID")
