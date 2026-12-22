use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};

use {{module}}_server::{handle, route};

#[test]
fn health_route_is_ok() {
    let response = route("GET", "/health");
    assert_eq!(response.status, 200);
    assert_eq!(response.body, "ok\n");
}

#[test]
fn unknown_routes_are_not_found() {
    assert_eq!(route("GET", "/missing").status, 404);
    assert_eq!(route("POST", "/health").status, 404);
}

#[test]
fn health_endpoint_answers_over_tcp() {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
    let addr = listener.local_addr().expect("local addr");
    let mut client = TcpStream::connect(addr).expect("connect");
    let (server_stream, _) = listener.accept().expect("accept");
    let server = std::thread::spawn(move || handle(server_stream));

    client
        .write_all(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        .expect("write request");
    let mut raw = String::new();
    client.read_to_string(&mut raw).expect("read response");
    server.join().expect("server thread").expect("serve");

    assert!(raw.starts_with("HTTP/1.1 200 OK"), "{raw}");
    assert!(raw.ends_with("ok\n"), "{raw}");
}
