//! Minimal HTTP surface for {{slug}}.
//!
//! The scaffold deliberately has no web framework and no dependencies: the only
//! required endpoint is `/health`, and `cargo test --workspace` must run offline
//! on a fresh machine.

use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};

/// One response the server can send.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Response {
    pub status: u16,
    pub body: &'static str,
}

impl Response {
    fn reason(self) -> &'static str {
        match self.status {
            200 => "OK",
            404 => "Not Found",
            _ => "Unknown",
        }
    }
}

/// Routes a request line to a response. Pure: no sockets, no I/O.
pub fn route(method: &str, path: &str) -> Response {
    match (method, path) {
        ("GET", "/health") => Response {
            status: 200,
            body: "ok\n",
        },
        ("GET", "/") => Response {
            status: 200,
            body: "{{slug}} is running\n",
        },
        _ => Response {
            status: 404,
            body: "not found\n",
        },
    }
}

/// Serves one accepted connection and closes it.
pub fn handle(stream: TcpStream) -> std::io::Result<()> {
    let mut reader = BufReader::new(stream.try_clone()?);
    let mut request_line = String::new();
    if reader.read_line(&mut request_line)? == 0 {
        return Ok(());
    }
    // Drain the headers; the scaffold does not read request bodies yet.
    loop {
        let mut header = String::new();
        if reader.read_line(&mut header)? == 0 || header == "\r\n" || header == "\n" {
            break;
        }
    }

    let mut parts = request_line.split_whitespace();
    let method = parts.next().unwrap_or("");
    let path = parts.next().unwrap_or("");
    let response = route(method, path);
    let payload = format!(
        "HTTP/1.1 {} {}\r\ncontent-type: text/plain; charset=utf-8\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{}",
        response.status,
        response.reason(),
        response.body.len(),
        response.body
    );

    let mut writer = stream;
    writer.write_all(payload.as_bytes())?;
    writer.flush()
}

/// Accepts connections forever, handling one at a time.
pub fn serve(listener: TcpListener) -> std::io::Result<()> {
    for stream in listener.incoming() {
        match stream {
            Ok(stream) => {
                let _ = handle(stream);
            }
            Err(error) => return Err(error),
        }
    }
    Ok(())
}
