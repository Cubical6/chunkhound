use duckdb::Connection;

use super::test_support::{config, file_with_n_chunks};
use super::DuckDbHnswBackend;
use crate::db::DbBackend;
use crate::types::{BatchResult, DbWriterBatch};

fn open_index() -> (tempfile::TempDir, DuckDbHnswBackend) {
    let tmp = tempfile::tempdir().expect("tempdir");
    let path = tmp.path().join("index.duckdb");
    let mut backend = DuckDbHnswBackend::new(config(path.to_string_lossy().into_owned()));
    backend.open().expect("open index");
    (tmp, backend)
}

fn seed_batch() -> DbWriterBatch {
    let mut file = file_with_n_chunks("a.py", 2, Some(4));
    for (index, chunk) in file.chunks.iter_mut().enumerate() {
        let line = 1 + 4 * index as i64;
        chunk.start_line = Some(line);
        chunk.end_line = Some(line + 1);
        chunk.start_byte = Some(10 * line);
        chunk.end_byte = Some(10 * line + 8);
        chunk.embedding = Some(vec![1.0 + index as f32; 4]);
    }
    DbWriterBatch {
        files: vec![file],
        delete_paths: vec![],
    }
}

fn write(backend: &mut DuckDbHnswBackend, batch: &DbWriterBatch) -> BatchResult {
    backend.prepare_write(batch).expect("prepare write");
    backend.write_batch_incremental(batch).expect("write batch")
}

fn chunk_ids(conn: &Connection) -> Vec<i64> {
    conn.prepare("SELECT id FROM chunks ORDER BY start_line, id")
        .expect("prepare chunk query")
        .query_map([], |row| row.get(0))
        .expect("query chunks")
        .collect::<Result<_, _>>()
        .expect("read chunks")
}

fn vectors(conn: &Connection) -> Vec<(i64, String, f32)> {
    // Query the embedding table directly: an orphan must show up too.
    conn.prepare("SELECT chunk_id, model, embedding[1] FROM embeddings_4 ORDER BY chunk_id, model")
        .expect("prepare vector query")
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
        .expect("query vectors")
        .collect::<Result<_, _>>()
        .expect("read vectors")
}

#[test]
fn moved_and_edited_chunks_persist_after_reopen_without_orphan_vectors() {
    let (_tmp, mut backend) = open_index();
    let mut batch = seed_batch();
    let file_id = write(&mut backend, &batch).file_ids[0];
    let before = chunk_ids(backend.conn_or_err().expect("conn"));
    let file = &mut batch.files[0];
    file.existing_file_id = Some(file_id);
    file.chunks[1].code = "def edited(): pass".into();
    let moved = &mut file.chunks[0];
    moved.chunk_type = "block".into();
    moved.symbol = Some("new symbol".into());
    moved.start_line = Some(2);
    moved.end_line = Some(3);
    moved.start_byte = Some(12);
    moved.end_byte = Some(20);
    for chunk in &mut file.chunks {
        chunk.embedding = None;
    }

    let result = write(&mut backend, &batch);
    assert_eq!(result.chunks_written, 2);
    assert_eq!(result.embeddings_written, 0);
    backend.close().expect("close");
    backend.open().expect("reopen");

    let conn = backend.conn_or_err().expect("conn");
    let after = chunk_ids(conn);
    assert_eq!(after.len(), 2);
    assert_eq!(after[0], before[0]);
    assert_ne!(after[1], before[1]);
    let row: (String, String, i64, i64, i64, i64) = conn
        .query_row(
            "SELECT chunk_type, symbol, start_line, end_line, start_byte, end_byte \
             FROM chunks WHERE id = ?",
            [before[0]],
            |row| {
                Ok((
                    row.get(0)?,
                    row.get(1)?,
                    row.get(2)?,
                    row.get(3)?,
                    row.get(4)?,
                    row.get(5)?,
                ))
            },
        )
        .expect("read moved chunk");
    assert_eq!(row, ("block".into(), "new symbol".into(), 2, 3, 12, 20));
    assert_eq!(vectors(conn), vec![(before[0], "test-model".into(), 1.0)]);
}

#[test]
fn duplicate_text_keeps_exact_position_once_then_inserts_an_extra_copy() {
    let (_tmp, mut backend) = open_index();
    let mut batch = seed_batch();
    batch.files[0].chunks[0].code = batch.files[0].chunks[1].code.clone();
    write(&mut backend, &batch);
    let before = chunk_ids(backend.conn_or_err().expect("conn"));

    let chunks = &mut batch.files[0].chunks;
    chunks.remove(0);
    chunks[0].embedding = None;
    write(&mut backend, &batch);
    let conn = backend.conn_or_err().expect("conn");
    assert_eq!(chunk_ids(conn), vec![before[1]]);
    assert_eq!(vectors(conn), vec![(before[1], "test-model".into(), 2.0)]);

    let chunks = &mut batch.files[0].chunks;
    let mut added = chunks[0].clone();
    added.start_line = Some(1);
    added.end_line = Some(2);
    added.start_byte = Some(10);
    added.end_byte = Some(18);
    added.embedding = Some(vec![3.0; 4]);
    chunks.insert(0, added);
    write(&mut backend, &batch);
    let conn = backend.conn_or_err().expect("conn");
    let after = chunk_ids(conn);
    assert_eq!(after.len(), 2);
    assert_eq!(after[1], before[1]);
    assert_eq!(
        vectors(conn),
        vec![
            (before[1], "test-model".into(), 2.0),
            (after[0], "test-model".into(), 3.0),
        ]
    );
}

#[test]
fn duplicate_text_reserves_contextual_vectors_before_using_raw_vectors() {
    let publish = r#"{"rule_target":"publish:"}"#;
    let install = r#"{"rule_target":"install:"}"#;
    for (case, contexts, shifts) in [
        ("publish first", [publish, install], [8, 8]),
        ("install first", [install, publish], [8, 8]),
        ("raw at publish position", [publish, install], [0, 8]),
    ] {
        let (_tmp, mut backend) = open_index();
        let mut batch = seed_batch();
        let chunks = &mut batch.files[0].chunks;
        chunks[0].code = chunks[1].code.clone();
        chunks[1].metadata = Some(publish.into());
        write(&mut backend, &batch);
        let before = chunk_ids(backend.conn_or_err().expect("conn"));
        let (raw_id, publish_id) = (before[0], before[1]);

        let chunks = &mut batch.files[0].chunks;
        for ((chunk, context), shift) in chunks.iter_mut().zip(contexts).zip(shifts) {
            chunk.start_line = chunk.start_line.map(|line| line + shift);
            chunk.end_line = chunk.end_line.map(|line| line + shift);
            chunk.start_byte = chunk.start_byte.map(|byte| byte + shift * 10);
            chunk.end_byte = chunk.end_byte.map(|byte| byte + shift * 10);
            chunk.metadata = None;
            chunk.embed_context = Some(context.into());
            chunk.embedding = None;
        }
        write(&mut backend, &batch);

        let conn = backend.conn_or_err().expect("conn");
        let expected_ids = if contexts[0] == publish {
            [publish_id, raw_id]
        } else {
            [raw_id, publish_id]
        };
        assert_eq!(chunk_ids(conn), expected_ids, "{case}");
        assert_eq!(
            vectors(conn),
            vec![
                (raw_id, "test-model".into(), 1.0),
                (publish_id, "test-model".into(), 2.0),
            ],
            "{case}"
        );
    }
}

#[test]
fn fresh_vector_replaces_only_the_same_provider_and_model() {
    let (_tmp, mut backend) = open_index();
    let mut batch = seed_batch();
    batch.files[0].chunks.truncate(1);
    write(&mut backend, &batch);
    let id = chunk_ids(backend.conn_or_err().expect("conn"))[0];

    let chunk = &mut batch.files[0].chunks[0];
    chunk.model = Some("other-model".into());
    chunk.embedding = Some(vec![7.0; 4]);
    write(&mut backend, &batch);

    let chunk = &mut batch.files[0].chunks[0];
    chunk.model = Some("test-model".into());
    chunk.embedding = Some(vec![9.0; 4]);
    write(&mut backend, &batch);
    let conn = backend.conn_or_err().expect("conn");
    assert_eq!(chunk_ids(conn), vec![id]);
    assert_eq!(
        vectors(conn),
        vec![
            (id, "other-model".into(), 7.0),
            (id, "test-model".into(), 9.0),
        ]
    );
}

#[test]
fn file_language_change_drops_vectors_even_when_chunk_language_matches() {
    let (_tmp, mut backend) = open_index();
    let mut batch = seed_batch();
    batch.files[0].language = None;
    let file_id = write(&mut backend, &batch).file_ids[0];
    let before = chunk_ids(backend.conn_or_err().expect("conn"));

    batch.files[0].language = Some("python".into());
    for chunk in &mut batch.files[0].chunks {
        chunk.embedding = None;
    }
    assert_eq!(write(&mut backend, &batch).file_ids, vec![file_id]);
    let conn = backend.conn_or_err().expect("conn");
    let language: String = conn
        .query_row("SELECT language FROM files", [], |row| row.get(0))
        .expect("read file language");
    assert_eq!(language, "python");
    let after = chunk_ids(conn);
    assert_eq!(after.len(), before.len());
    assert!(after.iter().all(|id| !before.contains(id)));
    assert!(vectors(conn).is_empty());
}

#[test]
fn interrupted_prepare_keeps_vectors_and_dirty_file_until_next_write() {
    let (_tmp, mut backend) = open_index();
    let mut batch = seed_batch();
    write(&mut backend, &batch);
    let before = chunk_ids(backend.conn_or_err().expect("conn"));

    let file = &mut batch.files[0];
    file.mtime = Some(3.0);
    file.content_hash = Some("edited".into());
    file.chunks[0].start_line = Some(2);
    file.chunks[1].code = "def edited(): pass".into();
    for chunk in &mut file.chunks {
        chunk.embedding = None;
    }
    backend.prepare_write(&batch).expect("prepare only");
    backend.close().expect("close between transactions");
    backend.open().expect("reopen between transactions");

    let conn = backend.conn_or_err().expect("conn");
    let dirty: bool = conn
        .query_row(
            "SELECT modified_time IS NULL AND content_hash IS NULL FROM files",
            [],
            |row| row.get(0),
        )
        .expect("read dirty marker");
    assert!(dirty);
    assert_eq!(chunk_ids(conn), vec![before[0]]);
    assert_eq!(vectors(conn), vec![(before[0], "test-model".into(), 1.0)]);

    backend.drop_all_hnsw_indexes().expect("enter bulk mode");
    write(&mut backend, &batch);
    let conn = backend.conn_or_err().expect("conn");
    let complete: bool = conn
        .query_row(
            "SELECT modified_time = to_timestamp(3) AND content_hash = 'edited' FROM files",
            [],
            |row| row.get(0),
        )
        .expect("read committed file state");
    assert!(complete);
    let after = chunk_ids(conn);
    assert_eq!(after.len(), 2);
    assert_eq!(after[0], before[0]);
    assert_ne!(after[1], before[1]);
    assert_eq!(vectors(conn), vec![(before[0], "test-model".into(), 1.0)]);
}

#[test]
fn context_must_match_as_json_and_kept_metadata_is_not_overwritten() {
    let (_tmp, mut backend) = open_index();
    let mut batch = seed_batch();
    let metadata = r#"{"rule_target":"install:","constants":{"A":1,"B":2},"extra":true}"#;
    for chunk in &mut batch.files[0].chunks {
        chunk.metadata = Some(metadata.into());
    }
    write(&mut backend, &batch);
    let before = chunk_ids(backend.conn_or_err().expect("conn"));

    let chunks = &mut batch.files[0].chunks;
    chunks[0].embed_context =
        Some(r#"{"constants":{"B":2,"A":1},"rule_target":"install:"}"#.into());
    chunks[1].embed_context =
        Some(r#"{"rule_target":"install:","constants":{"A":9,"B":2}}"#.into());
    for chunk in chunks {
        chunk.metadata = None;
        chunk.embedding = None;
    }
    write(&mut backend, &batch);
    let conn = backend.conn_or_err().expect("conn");
    let after = chunk_ids(conn);
    assert_eq!(after.len(), 2);
    assert_eq!(after[0], before[0]);
    assert_ne!(after[1], before[1]);
    assert_eq!(vectors(conn), vec![(before[0], "test-model".into(), 1.0)]);
    let metadata_for = |id| -> Option<String> {
        conn.query_row("SELECT metadata FROM chunks WHERE id = ?", [id], |row| {
            row.get(0)
        })
        .expect("read metadata")
    };
    assert_eq!(metadata_for(after[0]).as_deref(), Some(metadata));
    assert_eq!(metadata_for(after[1]), None);
}
