"""运行期配置，均可通过环境变量覆盖。"""
import os

# 持久化数据目录：内置源备份、交付文件、平台库都放在这里
DATA_DIR = os.environ.get("DATA_DIR", "/data")
SOURCE_DIR = os.path.join(DATA_DIR, "sources")
DELIVERY_DIR = os.path.join(DATA_DIR, "deliveries")
TMP_DIR = os.path.join(DATA_DIR, "tmp")
PLATFORM_DB = os.path.join(DATA_DIR, "platform.db")

# ---------- 主备回切演练 ----------
# 主库/备库文件目录：两库均由同一份内置备份复制而来，备库另预置号码差异
FAILOVER_DIR = os.path.join(DATA_DIR, "failover")
PRIMARY_DB = os.path.join(FAILOVER_DIR, "primary.db")
STANDBY_DB = os.path.join(FAILOVER_DIR, "standby.db")
# 构建主备两库所依据的内置备份编号
FAILOVER_SOURCE_CODE = os.environ.get("FAILOVER_SOURCE", "backup_2024q1")
# 回切逐客户写入之间的停顿秒数，便于在页面观察/操作暂缓
FAILOVER_BATCH_DELAY = float(os.environ.get("FAILOVER_BATCH_DELAY", "0.25"))
# 单组号码上限，防止异常提交
MAX_NUMBER_GROUP = int(os.environ.get("MAX_NUMBER_GROUP", "20"))

# 生成时每批拷贝的行数，以及每批之间的停顿秒数（便于观察暂停/继续）
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "20"))
BATCH_DELAY = float(os.environ.get("BATCH_DELAY", "0.15"))

# 测试用：生成过程中主动失败，验证“失败不发布半成品”
# 取值：none / customers / numbers / verify
FAIL_POINT = os.environ.get("FAIL_POINT", "none")

for _d in (DATA_DIR, SOURCE_DIR, DELIVERY_DIR, TMP_DIR, FAILOVER_DIR):
    os.makedirs(_d, exist_ok=True)
