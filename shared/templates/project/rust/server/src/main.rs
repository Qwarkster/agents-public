use std::net::TcpListener;

fn main() -> std::io::Result<()> {
    let addr = std::env::var("BIND_ADDR").unwrap_or_else(|_| "127.0.0.1:8080".to_string());
    let listener = TcpListener::bind(&addr)?;
    println!("{{slug}} listening on http://{addr}");
    {{module}}_server::serve(listener)
}
