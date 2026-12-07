"""Physical metadata shared by the MySQL and MariaDB profiles."""

from ..errors import SqlSyntaxError
from ..model import ACTIVE_INDEX, HISTORY_TABLE, META_TABLE, PROGRESS_TABLE
from ..sqltext import TokenKind, significant_tokens

DDL = {
    HISTORY_TABLE: """
        CREATE TABLE {history} (
            seq               INT             NOT NULL,
            migration_id      VARBINARY(200)   NOT NULL,
            fingerprint       VARCHAR(80)     NOT NULL,
            first_fingerprint VARCHAR(80)     NOT NULL,
            language          VARBINARY(10)   NOT NULL,
            `mode`            VARBINARY(12)   NOT NULL,
            status            VARBINARY(8)    NOT NULL,
            attempt           INT,
            started_at        DATETIME(6)     NOT NULL,
            last_attempt_at   DATETIME(6),
            finished_at       DATETIME(6),
            runner_host       VARCHAR(255),
            runner_user       VARCHAR(128),
            runner_pid        INT,
            db_session        VARCHAR(200),
            tool_version      VARCHAR(64)     NOT NULL,
            active_slot       TINYINT GENERATED ALWAYS AS
                              (CASE WHEN status = 'ACTIVE' THEN 1 ELSE NULL END) STORED,
            PRIMARY KEY (migration_id),
            CONSTRAINT m8_history_seq_uq UNIQUE (seq),
            CONSTRAINT m8_history_seq_ck CHECK (seq > 0),
            CONSTRAINT m8_history_lang_ck CHECK (language IN ('sql', 'python')),
            CONSTRAINT m8_history_mode_ck CHECK (`mode` IN ('atomic', 'restartable')),
            CONSTRAINT m8_history_status_ck CHECK (status IN ('ACTIVE', 'SUCCESS')),
            CONSTRAINT m8_history_attempt_ck CHECK (attempt IS NULL OR attempt > 0),
            CONSTRAINT m8_history_active_ck
                CHECK (status <> 'ACTIVE' OR (`mode` = 'restartable'
                       AND attempt IS NOT NULL AND finished_at IS NULL)),
            CONSTRAINT m8_history_success_ck CHECK (status <> 'SUCCESS' OR finished_at IS NOT NULL)
        ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin
    """,
    ACTIVE_INDEX: "CREATE UNIQUE INDEX {index} ON {history} (active_slot)",
    PROGRESS_TABLE: """
        CREATE TABLE {progress} (
            migration_id VARBINARY(200) NOT NULL,
            prog_key     VARBINARY(128) NOT NULL,
            prog_value   VARCHAR(4000) NOT NULL,
            updated_at   DATETIME(6)   NOT NULL,
            PRIMARY KEY (migration_id, prog_key),
            CONSTRAINT m8_progress_fk FOREIGN KEY (migration_id)
                REFERENCES {history} (migration_id),
            CONSTRAINT m8_progress_key_ck
                CHECK (OCTET_LENGTH(prog_key) BETWEEN 1 AND 128),
            CONSTRAINT m8_progress_value_ck CHECK (OCTET_LENGTH(prog_value) BETWEEN 1 AND 4000)
        ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin
    """,
    META_TABLE: """
        CREATE TABLE {meta} (
            meta_key         VARBINARY(30) NOT NULL,
            layout_version   INT           NOT NULL,
            adapter          VARCHAR(30)   NOT NULL,
            lock_provider    VARCHAR(30)   NOT NULL,
            lock_binding     VARCHAR(200)  NOT NULL,
            target_namespace VARCHAR(128)  NOT NULL,
            initialized_at   DATETIME(6)   NOT NULL,
            PRIMARY KEY (meta_key),
            CONSTRAINT m8_meta_singleton_ck CHECK (meta_key = 'singleton')
        ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin
    """,
}


def canonical(sql: str) -> tuple[tuple[TokenKind, str], ...] | None:
    """Compare server DDL tokens while preserving literals and quoted names."""
    try:
        tokens = significant_tokens(sql, mysql=True)
    except SqlSyntaxError:
        return None
    return tuple(
        (token.kind, token.upper if token.kind is TokenKind.WORD else token.text)
        for token in tokens
    )


# SHOW CREATE TABLE recorded on MySQL 8.4.13 and MariaDB 11.8.10.
# Compare the whole definition, including engine, columns, constraint expressions,
# and table options. The one-ACTIVE index is an independent initialization step.
_RECORDED = {
    "mysql": {
        HISTORY_TABLE: """
CREATE TABLE `m8_history` (
  `seq` int NOT NULL,
  `migration_id` varbinary(200) NOT NULL,
  `fingerprint` varchar(80) COLLATE utf8mb4_bin NOT NULL,
  `first_fingerprint` varchar(80) COLLATE utf8mb4_bin NOT NULL,
  `language` varbinary(10) NOT NULL,
  `mode` varbinary(12) NOT NULL,
  `status` varbinary(8) NOT NULL,
  `attempt` int DEFAULT NULL,
  `started_at` datetime(6) NOT NULL,
  `last_attempt_at` datetime(6) DEFAULT NULL,
  `finished_at` datetime(6) DEFAULT NULL,
  `runner_host` varchar(255) COLLATE utf8mb4_bin DEFAULT NULL,
  `runner_user` varchar(128) COLLATE utf8mb4_bin DEFAULT NULL,
  `runner_pid` int DEFAULT NULL,
  `db_session` varchar(200) COLLATE utf8mb4_bin DEFAULT NULL,
  `tool_version` varchar(64) COLLATE utf8mb4_bin NOT NULL,
  `active_slot` tinyint GENERATED ALWAYS AS ((case when (`status` = _utf8mb4'ACTIVE') then 1 else
    NULL end)) STORED,
  PRIMARY KEY (`migration_id`),
  UNIQUE KEY `m8_history_seq_uq` (`seq`),
  CONSTRAINT `m8_history_active_ck` CHECK (((`status` <> _utf8mb4'ACTIVE') or ((`mode` =
    _utf8mb4'restartable') and (`attempt` is not null) and (`finished_at` is null)))),
  CONSTRAINT `m8_history_attempt_ck` CHECK (((`attempt` is null) or (`attempt` > 0))),
  CONSTRAINT `m8_history_lang_ck` CHECK ((`language` in (_utf8mb4'sql',_utf8mb4'python'))),
  CONSTRAINT `m8_history_mode_ck` CHECK ((`mode` in (_utf8mb4'atomic',_utf8mb4'restartable'))),
  CONSTRAINT `m8_history_seq_ck` CHECK ((`seq` > 0)),
  CONSTRAINT `m8_history_status_ck` CHECK ((`status` in (_utf8mb4'ACTIVE',_utf8mb4'SUCCESS'))),
  CONSTRAINT `m8_history_success_ck` CHECK (((`status` <> _utf8mb4'SUCCESS') or (`finished_at` is
    not null)))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
""",
        PROGRESS_TABLE: """
CREATE TABLE `m8_progress` (
  `migration_id` varbinary(200) NOT NULL,
  `prog_key` varbinary(128) NOT NULL,
  `prog_value` varchar(4000) COLLATE utf8mb4_bin NOT NULL,
  `updated_at` datetime(6) NOT NULL,
  PRIMARY KEY (`migration_id`,`prog_key`),
  CONSTRAINT `m8_progress_fk` FOREIGN KEY (`migration_id`) REFERENCES `m8_history` (`migration_id`),
  CONSTRAINT `m8_progress_key_ck` CHECK ((length(`prog_key`) between 1 and 128)),
  CONSTRAINT `m8_progress_value_ck` CHECK ((length(`prog_value`) between 1 and 4000))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
""",
        META_TABLE: """
CREATE TABLE `m8_meta` (
  `meta_key` varbinary(30) NOT NULL,
  `layout_version` int NOT NULL,
  `adapter` varchar(30) COLLATE utf8mb4_bin NOT NULL,
  `lock_provider` varchar(30) COLLATE utf8mb4_bin NOT NULL,
  `lock_binding` varchar(200) COLLATE utf8mb4_bin NOT NULL,
  `target_namespace` varchar(128) COLLATE utf8mb4_bin NOT NULL,
  `initialized_at` datetime(6) NOT NULL,
  PRIMARY KEY (`meta_key`),
  CONSTRAINT `m8_meta_singleton_ck` CHECK ((`meta_key` = _utf8mb4'singleton'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
""",
    },
    "mariadb": {
        HISTORY_TABLE: """
CREATE TABLE `m8_history` (
  `seq` int(11) NOT NULL,
  `migration_id` varbinary(200) NOT NULL,
  `fingerprint` varchar(80) NOT NULL,
  `first_fingerprint` varchar(80) NOT NULL,
  `language` varbinary(10) NOT NULL,
  `mode` varbinary(12) NOT NULL,
  `status` varbinary(8) NOT NULL,
  `attempt` int(11) DEFAULT NULL,
  `started_at` datetime(6) NOT NULL,
  `last_attempt_at` datetime(6) DEFAULT NULL,
  `finished_at` datetime(6) DEFAULT NULL,
  `runner_host` varchar(255) DEFAULT NULL,
  `runner_user` varchar(128) DEFAULT NULL,
  `runner_pid` int(11) DEFAULT NULL,
  `db_session` varchar(200) DEFAULT NULL,
  `tool_version` varchar(64) NOT NULL,
  `active_slot` tinyint(4) GENERATED ALWAYS AS (case when `status` = 'ACTIVE' then 1 else NULL
    end) STORED,
  PRIMARY KEY (`migration_id`),
  UNIQUE KEY `m8_history_seq_uq` (`seq`),
  CONSTRAINT `m8_history_seq_ck` CHECK (`seq` > 0),
  CONSTRAINT `m8_history_lang_ck` CHECK (`language` in ('sql','python')),
  CONSTRAINT `m8_history_mode_ck` CHECK (`mode` in ('atomic','restartable')),
  CONSTRAINT `m8_history_status_ck` CHECK (`status` in ('ACTIVE','SUCCESS')),
  CONSTRAINT `m8_history_attempt_ck` CHECK (`attempt` is null or `attempt` > 0),
  CONSTRAINT `m8_history_active_ck` CHECK (`status` <> 'ACTIVE' or `mode` = 'restartable' and
    `attempt` is not null and `finished_at` is null),
  CONSTRAINT `m8_history_success_ck` CHECK (`status` <> 'SUCCESS' or `finished_at` is not null)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
""",
        PROGRESS_TABLE: """
CREATE TABLE `m8_progress` (
  `migration_id` varbinary(200) NOT NULL,
  `prog_key` varbinary(128) NOT NULL,
  `prog_value` varchar(4000) NOT NULL,
  `updated_at` datetime(6) NOT NULL,
  PRIMARY KEY (`migration_id`,`prog_key`),
  CONSTRAINT `m8_progress_fk` FOREIGN KEY (`migration_id`) REFERENCES `m8_history` (`migration_id`),
  CONSTRAINT `m8_progress_key_ck` CHECK (octet_length(`prog_key`) between 1 and 128),
  CONSTRAINT `m8_progress_value_ck` CHECK (octet_length(`prog_value`) between 1 and 4000)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
""",
        META_TABLE: """
CREATE TABLE `m8_meta` (
  `meta_key` varbinary(30) NOT NULL,
  `layout_version` int(11) NOT NULL,
  `adapter` varchar(30) NOT NULL,
  `lock_provider` varchar(30) NOT NULL,
  `lock_binding` varchar(200) NOT NULL,
  `target_namespace` varchar(128) NOT NULL,
  `initialized_at` datetime(6) NOT NULL,
  PRIMARY KEY (`meta_key`),
  CONSTRAINT `m8_meta_singleton_ck` CHECK (`meta_key` = 'singleton')
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
""",
    },
}


def definition(flavor: str, name: str, *, has_active_index: bool) -> str:
    recorded = _RECORDED[flavor][name]
    if name == HISTORY_TABLE and has_active_index:
        return recorded.replace(
            "  UNIQUE KEY `m8_history_seq_uq` (`seq`),",
            "  UNIQUE KEY `m8_history_seq_uq` (`seq`),\n"
            f"  UNIQUE KEY `{ACTIVE_INDEX}` (`active_slot`),",
        )
    return recorded
