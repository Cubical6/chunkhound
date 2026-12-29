use std::collections::hash_map::Entry;
use std::collections::{HashMap, HashSet};

use duckdb::{params_from_iter, Connection};

use super::DuckDbHnswBackend;
use crate::error::DbError;

// Shared on-disk format with duckdb/schema_constants.py.
const REBUILD_TABLE: &str = "chunkhound_hnsw_rebuild";
const CREATE_REBUILD_TABLE: &str = "CREATE TABLE IF NOT EXISTS chunkhound_hnsw_rebuild (
    index_name VARCHAR PRIMARY KEY, table_name VARCHAR NOT NULL, metric VARCHAR NOT NULL
)";

#[derive(Debug)]
pub(super) struct HnswIndexInfo {
    index_name: String,
    table_name: String,
    pub(super) metric: String,
}

// Keep the identifier boundaries and SQL whitespace in sync with schema_constants.py.
fn ddl_uses_hnsw(mut sql: &str) -> bool {
    let is_identifier_char =
        |c: char| c.is_ascii_alphanumeric() || matches!(c, '_' | '$') || !c.is_ascii();
    while let Some(first) = sql.chars().next() {
        if matches!(first, '\'' | '"') {
            sql = &sql[1..];
            loop {
                let Some((_, rest)) = sql.split_once(first) else {
                    return false;
                };
                if let Some(after_escape) = rest.strip_prefix(first) {
                    sql = after_escape;
                } else {
                    sql = rest;
                    break;
                }
            }
        } else if is_identifier_char(first) {
            let rest = sql.trim_start_matches(is_identifier_char);
            let word = &sql[..sql.len() - rest.len()];
            if word.eq_ignore_ascii_case("USING") && has_hnsw_method(rest) {
                return true;
            }
            sql = rest;
        } else {
            sql = &sql[first.len_utf8()..];
        }
    }
    false
}

fn has_hnsw_method(after_using: &str) -> bool {
    let is_sql_space = |c: char| matches!(c, ' ' | '\t'..='\r');
    let method = after_using.trim_start_matches(is_sql_space);
    if method.len() == after_using.len() {
        return false;
    }
    let expected = if method.starts_with('"') {
        "\"HNSW\""
    } else {
        "HNSW"
    };
    let Some((word, rest)) = method.split_at_checked(expected.len()) else {
        return false;
    };
    word.eq_ignore_ascii_case(expected) && rest.trim_start_matches(is_sql_space).starts_with('(')
}

impl DuckDbHnswBackend {
    fn hnsw_index_names(conn: &Connection) -> Result<Vec<(String, String)>, DbError> {
        let mut stmt = conn.prepare(&format!(
            "SELECT index_name, table_name, sql
             FROM duckdb_indexes()
             WHERE lower(table_name) SIMILAR TO '{}'
             AND schema_name = 'main' AND database_name = current_database()",
            Self::embedding_table_similar_pattern()
        ))?;
        let rows: Vec<(String, String, Option<String>)> = stmt
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
            .collect::<Result<_, _>>()?;

        Ok(rows
            .into_iter()
            .filter(
                |(name, _, sql)| match sql.as_deref().filter(|ddl| !ddl.is_empty()) {
                    Some(ddl) => ddl_uses_hnsw(ddl),
                    None => {
                        let key = name.to_ascii_lowercase();
                        key.starts_with("hnsw_") || key.starts_with("idx_hnsw_")
                    }
                },
            )
            .map(|(name, table, _)| (name, table))
            .collect())
    }

    pub(super) fn discover_hnsw_indexes(conn: &Connection) -> Result<Vec<HnswIndexInfo>, DbError> {
        Self::hnsw_index_names(conn)?
            .into_iter()
            .map(|(index_name, table_name)| {
                let metric = Self::extract_hnsw_metric(conn, &index_name, true)?;
                Ok(HnswIndexInfo {
                    index_name,
                    table_name,
                    metric,
                })
            })
            .collect()
    }

    /// Return the live HNSW similarity metric from `pragma_hnsw_index_info()`.
    ///
    /// DuckDB strips the `WITH (metric = '...')` clause from `duckdb_indexes().sql`,
    /// so the CREATE INDEX DDL alone cannot tell us the metric a dropped index used.
    /// Mirrors `_extract_hnsw_metric` in `duckdb_provider.py` — must be called while
    /// the index still exists (i.e. before it is dropped for a rebuild).
    fn extract_hnsw_metric(
        conn: &Connection,
        index_name: &str,
        allow_name_fallback: bool,
    ) -> Result<String, DbError> {
        let key = index_name.to_ascii_lowercase();
        match conn.query_row(
            "SELECT metric FROM pragma_hnsw_index_info()
             WHERE catalog_name = current_database() AND schema_name = 'main' AND
             translate(index_name, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz') = ?
             LIMIT 1",
            [&key],
            |row| row.get::<_, Option<String>>(0),
        ) {
            Ok(value) => normalize_metric(index_name, value.as_deref().unwrap_or_default()),
            Err(error) => {
                let encoded = name_encoded_metric(&key);
                if let Some(metric) = encoded.filter(|_| allow_name_fallback) {
                    log::warn!("Could not read metric for {index_name:?}: {error}; using name-encoded {metric}");
                    return Ok(metric.to_owned());
                }
                Err(DbError::Other(format!(
                    "Cannot determine metric for HNSW index {index_name:?}: {error}"
                )))
            }
        }
    }
}

fn supported_metric(metric: &str) -> bool {
    matches!(metric, "cosine" | "ip" | "l2sq")
}

fn normalize_metric(name: &str, metric: &str) -> Result<String, DbError> {
    // Python str.strip() also trims the four ASCII information separators.
    let normalized = metric
        .trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
        .to_lowercase();
    if !supported_metric(&normalized) {
        return Err(DbError::Other(format!(
            "Unsupported HNSW metric {metric:?} for index {name:?}"
        )));
    }
    Ok(normalized)
}

fn name_encoded_metric(name: &str) -> Option<&str> {
    let (prefix, metric) = name.strip_prefix("hnsw_")?.rsplit_once('_')?;
    let (identity, dims) = prefix.rsplit_once('_')?;
    let identifier = |value: &str| {
        value.starts_with(|c: char| c.is_ascii_alphabetic())
            && !value.ends_with('_')
            && !value.contains("__")
            && value
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_')
    };
    let builder_name = identity
        .match_indices('_')
        .any(|(offset, _)| identifier(&identity[..offset]) && identifier(&identity[offset + 1..]));
    (builder_name
        && !dims.is_empty()
        && (dims.len() == 1 || !dims.starts_with('0'))
        && dims.bytes().all(|b| b.is_ascii_digit())
        && supported_metric(metric))
    .then_some(metric)
}

fn quote_identifier(name: &str) -> String {
    format!("\"{}\"", name.replace('"', "\"\""))
}

fn journal_exists(conn: &Connection, catalog: &str) -> Result<bool, DbError> {
    Ok(conn.query_row(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables
         WHERE table_catalog = ? AND table_schema = 'main' AND table_type = 'BASE TABLE'
         AND lower(table_name) = ?)",
        [catalog, REBUILD_TABLE],
        |row| row.get(0),
    )?)
}

fn read_descriptors(
    conn: &Connection,
    prune_duplicates: bool,
) -> Result<Vec<HnswIndexInfo>, DbError> {
    let mut stmt = conn.prepare(&format!(
        "SELECT index_name, table_name, metric FROM {REBUILD_TABLE} ORDER BY index_name"
    ))?;
    let rows = stmt.query_map([], |row| {
        Ok(HnswIndexInfo {
            index_name: row.get(0)?,
            table_name: row.get(1)?,
            metric: row.get(2)?,
        })
    })?;
    let mut positions: HashMap<String, usize> = HashMap::new();
    let mut unique: Vec<HnswIndexInfo> = Vec::new();
    let mut duplicates = Vec::new();
    for row in rows {
        let row = row?;
        let key = row.index_name.to_ascii_lowercase();
        match positions.entry(key) {
            Entry::Occupied(entry) => {
                if prune_duplicates {
                    let kept = &unique[*entry.get()];
                    log::warn!(
                        "Discarding duplicate HNSW journal row {:?} on {:?} (metric {:?}); \
                         keeping {:?} on {:?} (metric {:?})",
                        row.index_name,
                        row.table_name,
                        row.metric,
                        kept.index_name,
                        kept.table_name,
                        kept.metric
                    );
                    duplicates.push(row.index_name);
                }
            }
            Entry::Vacant(entry) => {
                entry.insert(unique.len());
                unique.push(row);
            }
        }
    }
    if !duplicates.is_empty() {
        let params = vec!["?"; duplicates.len()].join(", ");
        conn.execute(
            &format!("DELETE FROM {REBUILD_TABLE} WHERE index_name IN ({params})"),
            params_from_iter(&duplicates),
        )?;
    }
    Ok(unique)
}

fn taken_index_names(conn: &Connection) -> Result<HashSet<String>, DbError> {
    let mut stmt = conn.prepare(
        "SELECT index_name FROM duckdb_indexes()
         WHERE database_name = current_database() AND schema_name = 'main'",
    )?;
    let names = stmt
        .query_map([], |row| Ok(row.get::<_, String>(0)?.to_ascii_lowercase()))?
        .collect::<Result<_, _>>()?;
    Ok(names)
}

pub(super) fn validate_journal_for_compaction(conn: &Connection) -> Result<(), DbError> {
    let catalog: String = conn.query_row("SELECT current_database()", [], |row| row.get(0))?;
    if !journal_exists(conn, &catalog)? {
        return Ok(());
    }
    let pending = read_descriptors(conn, false)?;
    if pending.is_empty() {
        return Ok(());
    }
    let tables: HashSet<_> = DuckDbHnswBackend::discover_embedding_tables(conn)?
        .into_iter()
        .map(|(table, _)| table.to_ascii_lowercase())
        .collect();
    let live: HashSet<_> = DuckDbHnswBackend::hnsw_index_names(conn)?
        .into_iter()
        .map(|(name, table)| (name.to_ascii_lowercase(), table.to_ascii_lowercase()))
        .collect();
    let taken = taken_index_names(conn)?;
    for idx in pending {
        let key = (
            idx.index_name.to_ascii_lowercase(),
            idx.table_name.to_ascii_lowercase(),
        );
        if !tables.contains(&key.1) {
            continue;
        }
        normalize_metric(&idx.index_name, &idx.metric).map_err(|error| {
            DbError::HnswRebuildBlocked {
                index_name: idx.index_name.clone(),
                reason: error.to_string(),
            }
        })?;
        if taken.contains(&key.0) && !live.contains(&key) {
            return Err(DbError::HnswRebuildBlocked {
                index_name: idx.index_name,
                reason: "name is in use".into(),
            });
        }
    }
    Ok(())
}

fn save_descriptors<'a>(
    conn: &Connection,
    indexes: &'a [HnswIndexInfo],
    skip_blocked: bool,
) -> Result<Vec<&'a HnswIndexInfo>, DbError> {
    if indexes.is_empty() {
        return Ok(Vec::new());
    }
    conn.execute_batch(CREATE_REBUILD_TABLE)?;
    let pending: HashMap<_, _> = read_descriptors(conn, true)?
        .into_iter()
        .map(|idx| (idx.index_name.to_ascii_lowercase(), idx))
        .collect();
    let mut missing = Vec::new();
    let mut staged = Vec::new();
    for idx in indexes {
        let name = &idx.index_name;
        if let Some(saved) = pending.get(&name.to_ascii_lowercase()) {
            let validation = if saved.table_name.eq_ignore_ascii_case(&idx.table_name) {
                normalize_metric(name, &saved.metric).map(|_| ())
            } else {
                Err(DbError::Other(format!(
                    "Pending HNSW index {name:?} belongs to another table"
                )))
            };
            if let Err(error) = validation {
                if !skip_blocked {
                    return Err(DbError::HnswRebuildBlocked {
                        index_name: name.clone(),
                        reason: error.to_string(),
                    });
                }
                log::warn!("Keeping HNSW index {name:?} in place: {error}");
                continue;
            }
        } else {
            missing.push(idx);
        }
        staged.push(idx);
    }
    if !missing.is_empty() {
        let values = vec!["(?, ?, ?)"; missing.len()].join(", ");
        let params = missing
            .iter()
            .flat_map(|idx| [&idx.index_name, &idx.table_name, &idx.metric]);
        conn.execute(
            &format!("INSERT INTO {REBUILD_TABLE} VALUES {values}"),
            params_from_iter(params),
        )?;
    }
    Ok(staged)
}

pub(super) fn stage_rebuild_journal(
    conn: &Connection,
    indexes: &[HnswIndexInfo],
) -> Result<(), DbError> {
    if journal_exists(conn, "src")? {
        conn.execute_batch(CREATE_REBUILD_TABLE)?;
        conn.execute_batch(&format!(
            "INSERT INTO {REBUILD_TABLE} SELECT index_name, table_name, metric FROM src.{REBUILD_TABLE}"
        ))?;
    }
    save_descriptors(conn, indexes, false).map(|_| ())
}

pub(super) fn drop_all_hnsw_indexes(backend: &mut DuckDbHnswBackend) -> Result<(), DbError> {
    let indexes = DuckDbHnswBackend::discover_hnsw_indexes(backend.conn_or_err()?)?;
    backend.hnsw_bulk_mode = true;
    if indexes.is_empty() {
        return Ok(());
    }

    let conn = backend.conn_or_err()?;
    let tx = conn.unchecked_transaction()?;
    let staged = save_descriptors(&tx, &indexes, true)?;
    #[cfg(test)]
    let fail_at = backend
        .fail_drop_after
        .and_then(|n| staged.get(n))
        .map(|idx| idx.index_name.as_str());
    for idx in &staged {
        #[cfg(test)]
        if fail_at == Some(idx.index_name.as_str()) {
            return Err(DbError::Other(
                "simulated mid-loop HNSW drop failure".into(),
            ));
        }
        tx.execute(
            &format!("DROP INDEX {}", quote_identifier(&idx.index_name)),
            [],
        )?;
    }
    tx.commit()?;
    conn.execute_batch("CHECKPOINT")?;
    Ok(())
}

pub(super) fn ensure_all_hnsw_indexes(backend: &mut DuckDbHnswBackend) -> Result<(), DbError> {
    backend.hnsw_bulk_mode = false;
    ensure_hnsw_indexes(backend.conn_or_err()?, backend.has_vss)
}

pub(super) fn ensure_hnsw_indexes(conn: &Connection, has_vss: bool) -> Result<(), DbError> {
    let catalog: String = conn.query_row("SELECT current_database()", [], |row| row.get(0))?;
    let pending = journal_exists(conn, &catalog)?;
    if !has_vss {
        if pending {
            log::warn!("Pending HNSW rebuild deferred until VSS is available");
        }
        return Ok(());
    }
    let indexes = if pending {
        read_descriptors(conn, true)?
    } else {
        Vec::new()
    };
    let live: HashSet<_> = DuckDbHnswBackend::hnsw_index_names(conn)?
        .into_iter()
        .map(|(name, table)| (name.to_ascii_lowercase(), table.to_ascii_lowercase()))
        .collect();
    let mut tables = DuckDbHnswBackend::discover_embedding_tables(conn)?;
    tables.sort_unstable();
    let existing: HashSet<_> = tables
        .iter()
        .map(|(name, _)| name.to_ascii_lowercase())
        .collect();
    let mut taken = taken_index_names(conn)?;
    // DuckDB VSS HNSW builds can be CPU-intensive.  Increase the thread
    // count and disable any internal timeout so large tables don't fail.
    let _ = conn.execute_batch("SET threads = 8");
    // Build inside a closure so a failed CREATE INDEX/CHECKPOINT can't
    // skip the thread-count restore below via an early `?` return —
    // otherwise this connection would stay pinned at 8 threads and
    // compete with a concurrently-running embed thread pool.
    let build_result: Result<(), DbError> = (|| {
        let mut created = false;
        let mut deferred = Vec::new();
        let mut indexed_tables = HashSet::new();
        for idx in indexes {
            let HnswIndexInfo {
                index_name,
                table_name,
                metric,
            } = idx;
            let key = (
                index_name.to_ascii_lowercase(),
                table_name.to_ascii_lowercase(),
            );
            if !existing.contains(&key.1) {
                log::warn!(
                    "Discarding pending HNSW index {:?}: table {:?} is gone",
                    index_name,
                    table_name
                );
                continue;
            }
            let metric = match normalize_metric(&index_name, &metric) {
                Ok(metric) => metric,
                Err(error) => {
                    log::warn!("Leaving HNSW index {index_name:?} pending: {error}");
                    deferred.push(index_name);
                    indexed_tables.insert(key.1);
                    continue;
                }
            };
            let name = quote_identifier(&index_name);
            if live.contains(&key) {
                match DuckDbHnswBackend::extract_hnsw_metric(conn, &index_name, false) {
                    Ok(actual) if actual == metric => continue,
                    Ok(_) => (),
                    Err(error) => {
                        log::warn!("Cannot verify live HNSW index {name}: {error}");
                    }
                }
                log::warn!("Restoring journaled metric {metric:?} for {name}");
                conn.execute_batch(&format!("DROP INDEX {name}"))?;
            } else if taken.contains(&key.0) {
                log::warn!("Leaving HNSW index {name} pending: name is in use");
                deferred.push(index_name);
                indexed_tables.insert(key.1);
                continue;
            }
            let table = quote_identifier(&table_name);
            conn.execute_batch(&format!(
                "CREATE INDEX {name} ON {table} USING HNSW (embedding) \
                 WITH (metric = '{metric}')"
            ))?;
            taken.insert(key.0);
            indexed_tables.insert(key.1);
            created = true;
        }
        indexed_tables.extend(live.into_iter().map(|(_, table)| table));
        taken.extend(deferred.iter().map(|name| name.to_ascii_lowercase()));
        for (table, dims) in &tables {
            if !indexed_tables.contains(&table.to_ascii_lowercase()) {
                let base = format!("idx_hnsw_{dims}");
                let mut name = base.clone();
                let mut suffix = 0;
                while !taken.insert(name.clone()) {
                    suffix += 1;
                    name = format!("{base}_{suffix}");
                }
                let name = quote_identifier(&name);
                let table = quote_identifier(table);
                conn.execute_batch(&format!(
                    "CREATE INDEX {name} ON {table} USING HNSW (embedding) WITH (metric = 'cosine')"
                ))?;
                created = true;
            }
        }
        if created || pending {
            conn.execute_batch("CHECKPOINT")?;
        }
        if !deferred.is_empty() {
            // Match exact primary keys; legacy journals can contain case variants.
            let params = vec!["?"; deferred.len()].join(", ");
            let table = REBUILD_TABLE;
            let sql = format!("DELETE FROM {table} WHERE index_name NOT IN ({params})");
            conn.execute(&sql, params_from_iter(&deferred))?;
        } else if pending {
            conn.execute_batch(&format!("DROP TABLE {REBUILD_TABLE}"))?;
        }
        Ok(())
    })();
    // Restore a conservative thread count — this connection may still be
    // used for a concurrent write loop (the streaming pipeline's store
    // thread writes/checkpoints while the embed thread's rayon pool is
    // active), which must not compete with DuckDB's own internal
    // parallelism for this machine's cores. Unconditional: must run
    // whether or not the index build above succeeded.
    let _ = conn.execute_batch("SET threads = 1");
    build_result
}

#[cfg(test)]
mod hnsw_tests {
    use super::*;
    use crate::db::DbBackend;

    #[test]
    fn embedding_discovery_includes_uppercase_tables_but_not_views() {
        let conn = Connection::open_in_memory().expect("open");
        let cols = DuckDbHnswBackend::embedding_columns_ddl(3);
        conn.execute_batch(&format!(
            r#"CREATE SEQUENCE embeddings_id_seq START 1;
               CREATE TABLE "EMBEDDINGS_3" ({cols});
               CREATE VIEW embeddings_4 AS SELECT * FROM "EMBEDDINGS_3";"#,
        ))
        .expect("create embedding table and view");
        assert_eq!(
            DuckDbHnswBackend::discover_embedding_tables(&conn).expect("discover tables"),
            vec![("EMBEDDINGS_3".to_owned(), 3)]
        );
    }

    #[test]
    fn hnsw_discovery_ignores_method_text_in_plain_index_names() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let db_path = tmp.path().join("test.db").to_string_lossy().into_owned();
        let mut backend = DuckDbHnswBackend::new(super::super::test_support::config(db_path));
        backend.open().expect("open");
        if !backend.has_vss {
            eprintln!("VSS extension unavailable, skipping");
            return;
        }
        let conn = backend.conn_or_err().expect("conn");
        DuckDbHnswBackend::ensure_embedding_table_dims(conn, 3).expect("create embeddings_3");
        conn.execute_batch(
            r#"CREATE INDEX "x USING HNSW (y" ON embeddings_3 (chunk_id);
               CREATE INDEX real_hnsw ON embeddings_3 USING HNSW (embedding);"#,
        )
        .expect("create ART and HNSW indexes");
        assert_eq!(
            DuckDbHnswBackend::hnsw_index_names(conn).expect("discover indexes"),
            vec![("real_hnsw".to_owned(), "embeddings_3".to_owned())]
        );
    }

    #[test]
    fn reopening_recovers_dropped_hnsw_name_and_metric() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let db_path = tmp.path().join("test.db").to_string_lossy().into_owned();
        let config = crate::db::DbConfig {
            db_path: db_path.clone(),
            compaction_threshold: Some(0.3),
            compaction_min_size_bytes: 52_428_800,
            insert_batch_size: 100,
        };
        let mut backend = DuckDbHnswBackend::new(config);
        backend.open().expect("open");

        if !backend.has_vss {
            eprintln!("VSS extension unavailable, skipping ensure_all_hnsw_indexes metric test");
            return;
        }

        // Create an embedding table and a non-cosine HNSW index.
        {
            let conn = backend.conn_or_err().expect("conn");
            DuckDbHnswBackend::ensure_embedding_table_dims(conn, 3).expect("create embeddings_3");
            conn.execute_batch(
                "CREATE INDEX \"custom-l2sq\" ON embeddings_3 USING HNSW (embedding) WITH (metric = 'l2sq')",
            )
            .expect("create l2sq HNSW index");
        }
        backend.known_dims.insert(3);

        backend.drop_all_hnsw_indexes().expect("drop");
        // Lose all process state without running the backend's normal close hook.
        drop(backend);
        let mut backend = DuckDbHnswBackend::new(super::super::test_support::config(db_path));
        backend.open().expect("recover pending HNSW indexes");

        let conn = backend.conn_or_err().expect("conn");
        let after = DuckDbHnswBackend::discover_hnsw_indexes(conn).expect("discover after ensure");
        assert_eq!(after.len(), 1);
        assert_eq!(after[0].index_name, "custom-l2sq");
        assert_eq!(
            after[0].metric, "l2sq",
            "ensure_all_hnsw_indexes must preserve the original non-cosine metric"
        );
    }

    #[test]
    fn reopening_replaces_live_hnsw_with_journaled_metric() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let db_path = tmp.path().join("overlap.db").to_string_lossy().into_owned();
        let config = || super::super::test_support::config(db_path.clone());
        let mut backend = DuckDbHnswBackend::new(config());
        backend.open().expect("open");
        if !backend.has_vss {
            eprintln!("VSS extension unavailable, skipping");
            return;
        }
        backend
            .write_batch(&super::super::test_support::embedding_batch("a", 3, 2))
            .expect("write embeddings");
        let conn = backend.conn_or_err().expect("conn");
        DuckDbHnswBackend::ensure_embedding_table_dims(conn, 4).expect("embeddings_4");
        conn.execute_batch(
            "DROP INDEX IF EXISTS idx_hnsw_3;
             CREATE INDEX idx_a ON embeddings_3 USING\n\t\"HnSw\" (embedding)
                 WITH (metric = 'cosine');",
        )
        .expect("create live replacement");
        conn.execute_batch(CREATE_REBUILD_TABLE).expect("journal");
        conn.execute_batch(
            "INSERT INTO chunkhound_hnsw_rebuild VALUES
                ('IDX_A', 'EMBEDDINGS_3', ' IP '), ('Idx_a', 'embeddings_3', 'l2sq'),
                ('idx_a', 'embeddings_4', 'ip');
             CHECKPOINT;",
        )
        .expect("persist journal alongside live replacement");
        drop(backend);

        let mut backend = DuckDbHnswBackend::new(config());
        backend.open().expect("reopen with conflicting live metric");
        let conn = backend.conn_or_err().expect("conn");
        let indexes = DuckDbHnswBackend::discover_hnsw_indexes(conn).expect("discover indexes");
        assert_eq!(indexes.len(), 2);
        assert!(indexes.iter().any(|idx| {
            idx.index_name == "IDX_A" && idx.table_name == "embeddings_3" && idx.metric == "ip"
        }));
        assert!(indexes
            .iter()
            .any(|idx| idx.index_name == "idx_hnsw_4" && idx.table_name == "embeddings_4"));
        let catalog: String = conn
            .query_row("SELECT current_database()", [], |row| row.get(0))
            .expect("catalog");
        assert!(!journal_exists(conn, &catalog).expect("check journal cleared"));
    }

    #[test]
    fn compaction_recovers_valid_journal_with_live_and_stale_entries() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let db_path = tmp.path().join("journal.db").to_string_lossy().into_owned();
        let config = super::super::test_support::config(db_path);
        let mut backend = DuckDbHnswBackend::new(config);
        backend.open().expect("open");
        if !backend.has_vss {
            eprintln!("VSS extension unavailable, skipping");
            return;
        }
        let conn = backend.conn_or_err().expect("conn");
        for dims in [3, 4] {
            DuckDbHnswBackend::ensure_embedding_table_dims(conn, dims).expect("table");
        }
        conn.execute_batch(
            "CREATE INDEX idx_hnsw_3 ON embeddings_3 USING HNSW (embedding)
                 WITH (metric = 'ip');
             CREATE INDEX idx_hnsw_4 ON embeddings_4 USING HNSW (embedding);
             CREATE TABLE discarded_by_compaction (id INTEGER)",
        )
        .expect("create indexes");
        backend.drop_all_hnsw_indexes().expect("drop indexes");
        let conn = backend.conn_or_err().expect("conn");
        conn.execute_batch(
            "CREATE INDEX idx_hnsw_3 ON embeddings_3 USING HNSW (embedding);
             DROP TABLE embeddings_4",
        )
        .expect("recreate wrong metric and retire embeddings_4");

        backend.run_compaction().expect("compact pending journal");

        let conn = backend.conn_or_err().expect("conn");
        let still_original: bool = conn
            .query_row(
                "SELECT EXISTS (SELECT 1 FROM duckdb_tables()
             WHERE table_name = 'discarded_by_compaction')",
                [],
                |row| row.get(0),
            )
            .expect("check compaction did not fall back");
        assert!(!still_original);
        let indexes = DuckDbHnswBackend::discover_hnsw_indexes(conn).expect("discover");
        assert_eq!(indexes.len(), 1);
        assert_eq!(indexes[0].index_name, "idx_hnsw_3");
        assert_eq!(indexes[0].metric, "ip");
    }

    #[test]
    fn open_preserves_custom_index_when_default_name_is_taken() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let db_path = tmp
            .path()
            .join("collision.db")
            .to_string_lossy()
            .into_owned();
        let config = || super::super::test_support::config(db_path.clone());
        let mut backend = DuckDbHnswBackend::new(config());
        backend.open().expect("open");
        if !backend.has_vss {
            eprintln!("VSS extension unavailable, skipping");
            return;
        }
        let conn = backend.conn_or_err().expect("conn");
        DuckDbHnswBackend::ensure_embedding_table_dims(conn, 3).expect("create embeddings_3");
        DuckDbHnswBackend::ensure_embedding_table_dims(conn, 4).expect("create embeddings_4");
        conn.execute_batch(
            "CREATE INDEX IDX_HNSW_4 ON embeddings_3 USING HNSW (embedding) WITH (metric = 'ip')",
        )
        .expect("create custom index");
        backend.close().expect("close");

        let mut backend = DuckDbHnswBackend::new(config());
        backend.open().expect("reopen with colliding default name");
        let indexes =
            DuckDbHnswBackend::discover_hnsw_indexes(backend.conn_or_err().expect("conn"))
                .expect("discover indexes");
        assert_eq!(indexes.len(), 2);
        assert!(indexes.iter().any(|idx| {
            idx.table_name == "embeddings_3" && idx.index_name == "IDX_HNSW_4" && idx.metric == "ip"
        }));
        assert!(indexes
            .iter()
            .any(|idx| { idx.table_name == "embeddings_4" && idx.metric == "cosine" }));
    }

    #[test]
    fn ensure_all_hnsw_indexes_restores_index_dropped_outside_lifecycle() {
        // Crash between write_batch's HNSW drop (Step 2) and recreate (Step 5) leaves
        // embeddings_N tables with data but no HNSW index. open() must detect this via
        // an unconditional ensure_all_hnsw_indexes() call and restore it.
        let tmp = tempfile::tempdir().expect("tempdir");
        let db_path = tmp.path().join("t.duckdb");
        let db_path_str = db_path.to_string_lossy().into_owned();

        let mut backend1 =
            DuckDbHnswBackend::new(super::super::test_support::config(db_path_str.clone()));
        backend1.open().expect("open");
        if !backend1.has_vss {
            eprintln!("VSS extension unavailable, skipping");
            return;
        }
        backend1
            .write_batch(&super::super::test_support::embedding_batch("a", 128, 50))
            .expect("write");
        backend1.close().expect("close");

        // Simulate a crash: drop the HNSW index behind the backend's back.
        {
            let conn = Connection::open(&db_path).expect("reopen raw");
            let _ = conn.execute_batch("LOAD vss");
            conn.execute_batch("DROP INDEX IF EXISTS idx_hnsw_128")
                .expect("drop index");
            conn.execute_batch("CHECKPOINT").expect("checkpoint");
            let remaining = DuckDbHnswBackend::discover_hnsw_indexes(&conn).expect("discover");
            assert!(
                remaining.is_empty(),
                "expected HNSW index to be absent after manual drop"
            );
        }

        let mut backend2 = DuckDbHnswBackend::new(super::super::test_support::config(db_path_str));
        backend2.open().expect("open");
        backend2.close().expect("close");

        let conn = Connection::open(&db_path).expect("reopen for verification");
        let _ = conn.execute_batch("LOAD vss");
        let restored = DuckDbHnswBackend::discover_hnsw_indexes(&conn).expect("discover");
        assert!(
            !restored.is_empty(),
            "HNSW index not restored after crash recovery"
        );
    }

    #[test]
    fn close_restores_hnsw_after_partial_drop_failure() {
        // If the second DROP fails, the journal and first DROP roll back together.
        let tmp = tempfile::tempdir().expect("tempdir");
        let db_path = tmp.path().join("t.duckdb");
        let db_path_str = db_path.to_string_lossy().into_owned();

        let mut backend = DuckDbHnswBackend::new(super::super::test_support::config(db_path_str));
        backend.open().expect("open");
        if !backend.has_vss {
            eprintln!("VSS extension unavailable, skipping");
            return;
        }
        backend
            .write_batch(&super::super::test_support::embedding_batch("a", 8, 2))
            .expect("write 8-dim");
        backend
            .write_batch(&super::super::test_support::embedding_batch("b", 16, 2))
            .expect("write 16-dim");
        backend.ensure_all_hnsw_indexes().expect("ensure");

        let before = {
            let conn = backend.conn_or_err().expect("conn");
            DuckDbHnswBackend::discover_hnsw_indexes(conn).expect("discover")
        };
        assert_eq!(before.len(), 2, "need two HNSW indexes to fail mid-loop");

        backend.fail_drop_after = Some(1);
        let drop_err = backend
            .drop_all_hnsw_indexes()
            .expect_err("second DROP should fail");
        assert!(
            drop_err.to_string().contains("simulated mid-loop"),
            "unexpected drop error: {drop_err}"
        );
        assert!(
            backend.hnsw_bulk_mode,
            "bulk mode must be set before the failing DROP"
        );

        backend.close().expect("close restores remaining indexes");

        let conn = Connection::open(&db_path).expect("reopen for verification");
        let _ = conn.execute_batch("LOAD vss");
        let restored = DuckDbHnswBackend::discover_hnsw_indexes(&conn).expect("discover");
        assert_eq!(
            restored.len(),
            2,
            "both HNSW indexes must exist after close() following a partial drop"
        );
    }
}
