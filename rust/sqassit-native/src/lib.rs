//! Native hot-path helpers for SQASSIT.
//!
//! The first module lives in Rust because it performs byte-heavy work on
//! every page render / cache fill: computing an ETag and pre-compressing the
//! HTML response once, instead of hashing and gzipping on every request in
//! Python.

use std::io::Write;

use flate2::write::GzEncoder;
use flate2::Compression;
use pyo3::exceptions::PyOSError;
use pyo3::prelude::*;
use sha2::{Digest, Sha256};

fn etag_for(data: &[u8]) -> String {
    let digest = Sha256::digest(data);
    let mut hex = String::with_capacity(32);
    for byte in digest.iter().take(16) {
        use std::fmt::Write as _;
        let _ = write!(&mut hex, "{byte:02x}");
    }
    format!("\"{hex}\"")
}

/// Returns `(etag, gzip_body)` for an HTML page body.
///
/// ETag matches the previous Python implementation: quoted first 32 hex chars
/// of SHA-256. Compression level is clamped to flate2's 0..=9 range.
#[pyfunction]
fn etag_and_gzip(data: &[u8], level: u32) -> PyResult<(String, Vec<u8>)> {
    let etag = etag_for(data);
    let level = level.min(9);
    let mut encoder = GzEncoder::new(Vec::new(), Compression::new(level));
    encoder
        .write_all(data)
        .map_err(|exc| PyOSError::new_err(format!("gzip write failed: {exc}")))?;
    let compressed = encoder
        .finish()
        .map_err(|exc| PyOSError::new_err(format!("gzip finish failed: {exc}")))?;
    Ok((etag, compressed))
}

#[pymodule]
fn sqassit_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(etag_and_gzip, module)?)?;
    Ok(())
}
