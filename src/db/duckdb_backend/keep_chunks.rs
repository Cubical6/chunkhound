use std::collections::{HashMap, HashSet, VecDeque};

use duckdb::{types::Value as SqlValue, Connection};
use serde_json::Value;

use crate::error::DbError;
use crate::types::{ChunkRecord, DbWriterBatch};

#[derive(Default, Eq, Hash, PartialEq)]
struct EmbedContext {
    constants: Option<Value>,
    rule_target: Option<Value>,
}

impl EmbedContext {
    fn parse(json: &str) -> Option<Self> {
        let value: Value = serde_json::from_str(json).ok()?;
        let object = value.as_object()?;
        Some(Self {
            constants: object.get("constants").cloned(),
            rule_target: object.get("rule_target").cloned(),
        })
    }
}

#[derive(Clone, Copy, Eq, Hash, PartialEq)]
struct Position {
    start_line: Option<i64>,
    end_line: Option<i64>,
    start_byte: Option<i64>,
    end_byte: Option<i64>,
}

impl From<&ChunkRecord> for Position {
    fn from(chunk: &ChunkRecord) -> Self {
        Self {
            start_line: chunk.start_line,
            end_line: chunk.end_line,
            start_byte: chunk.start_byte,
            end_byte: chunk.end_byte,
        }
    }
}

struct StoredChunk {
    id: i64,
    code: String,
    language: Option<String>,
    position: Position,
    context: EmbedContext,
}

#[derive(Eq, Hash, PartialEq)]
struct MatchKey<'a> {
    code: &'a str,
    language: Option<&'a str>,
    position: Option<Position>,
    context: &'a EmbedContext,
}

/// Resolve survivors by path, optionally limiting candidates to chunks with vectors.
/// In chunk-diff mode, only listed replacement IDs can match; an empty list matches none.
/// Match equal contexts before falling back to raw rows; each stage prefers exact
/// positions, then file order. The result follows the original batch order.
pub(super) fn match_kept_chunks(
    conn: &Connection,
    batch: &DbWriterBatch,
    embedding_tables: Option<&[String]>,
) -> Result<Vec<Vec<Option<i64>>>, DbError> {
    let mut kept: Vec<_> = batch
        .files
        .iter()
        .map(|file| vec![None; file.chunks.len()])
        .collect();
    if embedding_tables.is_some_and(|tables| tables.is_empty()) {
        return Ok(kept);
    }

    let file_indices: HashMap<_, _> = batch
        .files
        .iter()
        .enumerate()
        .filter(|(_, file)| !file.chunks.is_empty())
        .map(|(index, file)| (file.path.as_str(), index))
        .collect();
    if file_indices.is_empty() {
        return Ok(kept);
    }

    let placeholders = std::iter::repeat_n("?", file_indices.len())
        .collect::<Vec<_>>()
        .join(",");
    let mut files = conn.prepare(&format!(
        "SELECT path, id, language FROM files WHERE path IN ({placeholders})"
    ))?;
    let mut matching_files = HashMap::new();
    let mut rows = files.query(duckdb::params_from_iter(file_indices.keys().copied()))?;
    while let Some(row) = rows.next()? {
        let path: String = row.get(0)?;
        let id: i64 = row.get(1)?;
        let language: Option<String> = row.get(2)?;
        let index = file_indices[path.as_str()];
        if language == batch.files[index].language {
            matching_files.insert(id, index);
        }
    }
    if matching_files.is_empty() {
        return Ok(kept);
    }

    let stored = load_candidates(conn, &matching_files, embedding_tables)?;
    for (file_id, mut chunks) in stored {
        let index = matching_files[&file_id];
        let file = &batch.files[index];
        if let Some(ids) = &file.replaced_chunk_ids {
            let replaced_ids: HashSet<_> = ids.iter().copied().collect();
            chunks.retain(|chunk| replaced_ids.contains(&chunk.id));
        }
        match_file(&file.chunks, &chunks, &mut kept[index]);
    }
    Ok(kept)
}

fn load_candidates(
    conn: &Connection,
    files: &HashMap<i64, usize>,
    embedding_tables: Option<&[String]>,
) -> Result<HashMap<i64, Vec<StoredChunk>>, DbError> {
    let mut sql = String::from(
        "SELECT file_id, id, code, language, start_line, end_line, start_byte, end_byte, metadata \
         FROM chunks c WHERE file_id IN (SELECT unnest(?::BIGINT[]))",
    );
    if let Some(tables) = embedding_tables {
        let exists = tables
            .iter()
            .map(|table| format!("EXISTS (SELECT 1 FROM \"{table}\" e WHERE e.chunk_id = c.id)"))
            .collect::<Vec<_>>()
            .join(" OR ");
        sql.push_str(" AND (");
        sql.push_str(&exists);
        sql.push(')');
    }
    sql.push_str(" ORDER BY file_id, start_line NULLS LAST, start_byte NULLS LAST, id");
    let ids = serde_json::to_string(&files.keys().collect::<Vec<_>>())?;
    let mut stmt = conn.prepare(&sql)?;
    let mut rows = stmt.query([ids])?;
    let mut by_file: HashMap<i64, Vec<StoredChunk>> = HashMap::new();
    while let Some(row) = rows.next()? {
        let metadata: Option<String> = row.get(8)?;
        let context = match metadata {
            None => EmbedContext::default(),
            Some(json) => match EmbedContext::parse(&json) {
                Some(context) => context,
                // Invalid metadata cannot prove embedding compatibility.
                None => continue,
            },
        };
        by_file.entry(row.get(0)?).or_default().push(StoredChunk {
            id: row.get(1)?,
            code: row.get(2)?,
            language: row.get(3)?,
            position: Position {
                start_line: row.get(4)?,
                end_line: row.get(5)?,
                start_byte: row.get(6)?,
                end_byte: row.get(7)?,
            },
            context,
        });
    }
    Ok(by_file)
}

fn match_file(incoming: &[ChunkRecord], stored: &[StoredChunk], kept: &mut [Option<i64>]) {
    let raw = EmbedContext::default();
    let contexts: Vec<_> = incoming
        .iter()
        .map(|chunk| {
            chunk
                .embed_context
                .as_deref()
                .and_then(EmbedContext::parse)
                .unwrap_or_default()
        })
        .collect();
    let mut file_order: Vec<_> = (0..incoming.len()).collect();
    file_order.sort_by_key(|&index| {
        let chunk = &incoming[index];
        (
            chunk.start_line.is_none(),
            chunk.start_line,
            chunk.start_byte.is_none(),
            chunk.start_byte,
            index,
        )
    });

    let mut used = vec![false; stored.len()];
    // Finish both equal-context passes before spending raw rows on other contexts.
    let passes = [(true, true), (true, false), (false, true), (false, false)];
    for (own_context, exact_position) in passes {
        let mut buckets: HashMap<_, VecDeque<_>> = HashMap::new();
        for (index, chunk) in stored.iter().enumerate() {
            if !used[index] && (own_context || chunk.context == raw) {
                let key = MatchKey {
                    code: &chunk.code,
                    language: chunk.language.as_deref(),
                    position: exact_position.then_some(chunk.position),
                    context: &chunk.context,
                };
                buckets.entry(key).or_default().push_back(index);
            }
        }

        for &index in &file_order {
            if kept[index].is_some() {
                continue;
            }
            let chunk = &incoming[index];
            let key = MatchKey {
                code: &chunk.code,
                language: chunk.language.as_deref(),
                position: exact_position.then(|| Position::from(chunk)),
                context: if own_context { &contexts[index] } else { &raw },
            };
            if let Some(matched) = buckets.get_mut(&key).and_then(VecDeque::pop_front) {
                used[matched] = true;
                kept[index] = Some(stored[matched].id);
            }
        }
    }
}

/// Remove only chunks with no incoming match, together with all of their vectors.
pub(super) fn delete_unmatched_chunks(
    conn: &Connection,
    file_filter: &str,
    mut params: Vec<SqlValue>,
    embedding_tables: &[String],
    kept_ids: &[i64],
) -> Result<(), DbError> {
    let mut filter = file_filter.to_string();
    if !kept_ids.is_empty() {
        filter.push_str(" AND id NOT IN (SELECT unnest(?::BIGINT[]))");
        params.push(SqlValue::Text(serde_json::to_string(kept_ids)?));
    }
    for table in embedding_tables {
        conn.execute(
            &format!(
                "DELETE FROM \"{table}\" WHERE chunk_id IN (SELECT id FROM chunks WHERE {filter})"
            ),
            duckdb::params_from_iter(params.iter()),
        )?;
    }
    conn.execute(
        &format!("DELETE FROM chunks WHERE {filter}"),
        duckdb::params_from_iter(params),
    )?;
    Ok(())
}

/// Refresh mutable columns without replacing the metadata of a retained vector.
pub(super) fn update_kept_chunks(
    conn: &Connection,
    batch: &DbWriterBatch,
    kept: &[Vec<Option<i64>>],
    insert_batch_size: usize,
) -> Result<(), DbError> {
    let updates: Vec<_> = batch
        .files
        .iter()
        .zip(kept)
        .flat_map(|(file, ids)| file.chunks.iter().zip(ids))
        .filter_map(|(chunk, &id)| id.map(|id| (id, chunk)))
        .collect();
    for rows in updates.chunks(insert_batch_size.max(1)) {
        let values = std::iter::repeat_n(
            "(?::BIGINT,?::TEXT,?::TEXT,?::BIGINT,?::BIGINT,?::BIGINT,?::BIGINT)",
            rows.len(),
        )
        .collect::<Vec<_>>()
        .join(",");
        let sql = format!(
            "UPDATE chunks AS c SET chunk_type = v.chunk_type, symbol = v.symbol, \
             start_line = v.start_line, end_line = v.end_line, start_byte = v.start_byte, \
             end_byte = v.end_byte, updated_at = now() \
             FROM (VALUES {values}) AS v(id, chunk_type, symbol, start_line, end_line, \
                                      start_byte, end_byte) WHERE c.id = v.id"
        );
        let params = rows.iter().flat_map(|&(id, chunk)| {
            [
                SqlValue::BigInt(id),
                SqlValue::Text(chunk.chunk_type.clone()),
                chunk.symbol.clone().map_or(SqlValue::Null, SqlValue::Text),
                chunk.start_line.map_or(SqlValue::Null, SqlValue::BigInt),
                chunk.end_line.map_or(SqlValue::Null, SqlValue::BigInt),
                chunk.start_byte.map_or(SqlValue::Null, SqlValue::BigInt),
                chunk.end_byte.map_or(SqlValue::Null, SqlValue::BigInt),
            ]
        });
        conn.execute(&sql, duckdb::params_from_iter(params))?;
    }
    Ok(())
}
