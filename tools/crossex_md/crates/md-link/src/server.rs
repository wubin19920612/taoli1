//! UDS `SOCK_STREAM` 全双工传输、帧读写、`SO_PEERCRED` 验权与单会话/linger 生命周期管理。

use bytes::Bytes;
use md_proto::{
    clock, Frame, FrameHeader, GoodbyeMsg, HelloMsg, PingMsg, PongMsg, ProtoError, WelcomeMsg,
    FLAG_URGENT, FRAME_HEADER_SIZE, LAYOUT_FINGERPRINT, MSG_GOODBYE, MSG_HELLO, MSG_PING, MSG_PONG,
    MSG_WELCOME, TOP_LEVELS_N,
};
use std::io;
use std::time::Duration;
use thiserror::Error;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

pub const UDS_SNDBUF_BYTES: usize = 512 * 1024;
pub const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Debug, Error)]
pub enum LinkError {
    #[error("io error: {0}")]
    Io(#[from] io::Error),
    #[error("protocol error: {0}")]
    Proto(#[from] ProtoError),
    #[error("handshake failed: {0}")]
    Handshake(&'static str),
    #[error("peer credential denied: got uid={got}, expected uid={expected}")]
    PeerCredDenied { got: u32, expected: u32 },
    #[error("unexpected eof")]
    Eof,
}

pub async fn read_frame<R: AsyncRead + Unpin>(reader: &mut R) -> Result<Frame, LinkError> {
    let mut hdr_buf = [0u8; FRAME_HEADER_SIZE];
    match reader.read_exact(&mut hdr_buf).await {
        Ok(_) => {}
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => return Err(LinkError::Eof),
        Err(e) => return Err(LinkError::Io(e)),
    }
    let header = FrameHeader::decode(&hdr_buf)?;
    let mut payload = vec![0u8; header.payload_len as usize];
    if !payload.is_empty() {
        match reader.read_exact(&mut payload).await {
            Ok(_) => {}
            Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => return Err(LinkError::Eof),
            Err(e) => return Err(LinkError::Io(e)),
        }
    }
    Ok(Frame {
        header,
        payload: Bytes::from(payload),
    })
}

pub async fn write_frame<W: AsyncWrite + Unpin>(
    writer: &mut W,
    frame: &Frame,
) -> Result<(), LinkError> {
    let hdr = frame.header.to_bytes();
    writer.write_all(&hdr).await?;
    if !frame.payload.is_empty() {
        writer.write_all(&frame.payload).await?;
    }
    Ok(())
}

/// 执行服务端 `HELLO` → `WELCOME` 握手：核验 `layout_fingerprint` 与单调钟同源性基准。
pub async fn server_handshake<S>(
    stream: &mut S,
    linger_secs: u64,
) -> Result<HelloMsg, LinkError>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    let frame = tokio::time::timeout(HANDSHAKE_TIMEOUT, read_frame(stream))
        .await
        .map_err(|_| LinkError::Handshake("hello_timeout"))??;
    if frame.header.msg_type != MSG_HELLO {
        return Err(LinkError::Handshake("expected_hello"));
    }
    let hello: HelloMsg =
        serde_json::from_slice(&frame.payload).map_err(|e| LinkError::Proto(e.into()))?;
    if hello.layout_fingerprint != LAYOUT_FINGERPRINT {
        return Err(LinkError::Handshake("layout_fingerprint_mismatch"));
    }
    let t1_mono_ns = clock::mono_ns();
    let t1_wall_ns = clock::wall_ns();
    let welcome = WelcomeMsg {
        server_version: env!("CARGO_PKG_VERSION").to_string(),
        layout_fingerprint: LAYOUT_FINGERPRINT.to_string(),
        top_levels_n: TOP_LEVELS_N,
        session_gen: hello.session_gen,
        t0_mono_ns: hello.t0_mono_ns,
        t1_mono_ns,
        t1_wall_ns,
        linger_secs,
    };
    let resp = Frame::from_json(MSG_WELCOME, FLAG_URGENT, frame.header.seq_or_req_id, &welcome)?;
    write_frame(stream, &resp).await?;
    stream.flush().await?;
    Ok(hello)
}

/// 处理 `PING` 并构造即时 `PONG`（携带同源单调钟与墙钟时间戳）。
pub fn handle_ping(frame: &Frame) -> Result<Frame, LinkError> {
    debug_assert_eq!(frame.header.msg_type, MSG_PING);
    let ping: PingMsg =
        serde_json::from_slice(&frame.payload).map_err(|e| LinkError::Proto(e.into()))?;
    let pong = PongMsg {
        t0_mono_ns: ping.t0_mono_ns,
        t1_mono_ns: clock::mono_ns(),
        t1_wall_ns: clock::wall_ns(),
    };
    Ok(Frame::from_json(
        MSG_PONG,
        FLAG_URGENT,
        frame.header.seq_or_req_id,
        &pong,
    )?)
}

/// 解析 `GOODBYE` 帧判断是否立即释放（跳过 15s linger）。
pub fn parse_goodbye(frame: &Frame) -> Result<GoodbyeMsg, LinkError> {
    debug_assert_eq!(frame.header.msg_type, MSG_GOODBYE);
    let msg: GoodbyeMsg =
        serde_json::from_slice(&frame.payload).map_err(|e| LinkError::Proto(e.into()))?;
    Ok(msg)
}

#[cfg(unix)]
pub mod unix {
    use super::{LinkError, UDS_SNDBUF_BYTES};
    use std::fs;
    use std::io;
    use std::os::unix::fs::PermissionsExt;
    use std::path::Path;
    use tokio::net::{UnixListener, UnixStream};

    /// 验证对端 UID（`SO_PEERCRED`）；若配置了 `expected_uid` 且不匹配则立即拒绝。
    pub fn verify_peer_uid(stream: &UnixStream, expected_uid: Option<u32>) -> Result<u32, LinkError> {
        let cred = stream.peer_cred()?;
        let got = cred.uid();
        if let Some(expected) = expected_uid {
            if got != expected {
                return Err(LinkError::PeerCredDenied { got, expected });
            }
        }
        Ok(got)
    }

    /// 将 UDS 发送缓冲配置为 512KiB（抑制大 burst 局部阻塞并严控内核缓冲上限）。
    pub fn configure_stream_buffers(stream: &UnixStream) -> io::Result<()> {
        let _ = rustix::net::sockopt::set_socket_send_buffer_size(stream, UDS_SNDBUF_BYTES);
        Ok(())
    }

    /// 绑定 UDS 监听套接字（清理遗留旧文件并设置 0660 权限）。
    pub fn bind_uds_listener(path: &Path, mode: u32) -> io::Result<UnixListener> {
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() && !parent.exists() {
                fs::create_dir_all(parent)?;
            }
        }
        if path.exists() {
            let _ = fs::remove_file(path);
        }
        let listener = UnixListener::bind(path)?;
        fs::set_permissions(path, fs::Permissions::from_mode(mode))?;
        Ok(listener)
    }

    /// 通过 `/etc/passwd` 解析用户名对应的 UID（零 libc C FFI 依赖）。
    pub fn resolve_uid_by_username(username: &str) -> io::Result<u32> {
        let content = fs::read_to_string("/etc/passwd")?;
        for line in content.lines() {
            let mut parts = line.split(':');
            let Some(name) = parts.next() else { continue };
            let _pw = parts.next();
            let Some(uid_str) = parts.next() else { continue };
            if name == username {
                return uid_str.parse::<u32>().map_err(|_| {
                    io::Error::new(io::ErrorKind::InvalidData, "invalid_uid_in_passwd")
                });
            }
        }
        Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("user_not_found:{username}"),
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use md_proto::clock;

    #[tokio::test]
    async fn handshake_and_ping_pong_over_duplex() {
        let (mut client, mut server) = tokio::io::duplex(64 * 1024);
        let server_task = tokio::spawn(async move {
            let hello = server_handshake(&mut server, 15).await.unwrap();
            assert_eq!(hello.client_id, "py-test");
            let ping = read_frame(&mut server).await.unwrap();
            let pong = handle_ping(&ping).unwrap();
            write_frame(&mut server, &pong).await.unwrap();
            server.flush().await.unwrap();
            let gb = read_frame(&mut server).await.unwrap();
            let parsed = parse_goodbye(&gb).unwrap();
            assert!(parsed.release);
        });

        let t0 = clock::mono_ns();
        let hello = HelloMsg {
            client_id: "py-test".into(),
            session_gen: 1,
            layout_fingerprint: LAYOUT_FINGERPRINT.into(),
            t0_mono_ns: t0,
            t0_wall_ns: clock::wall_ns(),
            mode: "sentinel".into(),
        };
        let hello_frame = Frame::from_json(MSG_HELLO, FLAG_URGENT, 1, &hello).unwrap();
        write_frame(&mut client, &hello_frame).await.unwrap();
        client.flush().await.unwrap();

        let welcome_frame = read_frame(&mut client).await.unwrap();
        assert_eq!(welcome_frame.header.msg_type, MSG_WELCOME);
        let welcome: WelcomeMsg = serde_json::from_slice(&welcome_frame.payload).unwrap();
        let t2 = clock::mono_ns();
        assert_eq!(welcome.layout_fingerprint, LAYOUT_FINGERPRINT);
        assert_eq!(welcome.top_levels_n, 5);
        assert!(t0 <= welcome.t1_mono_ns && welcome.t1_mono_ns <= t2);

        let p0 = clock::mono_ns();
        let ping_frame = Frame::from_json(
            MSG_PING,
            FLAG_URGENT,
            2,
            &PingMsg {
                t0_mono_ns: p0,
                t0_wall_ns: clock::wall_ns(),
            },
        )
        .unwrap();
        write_frame(&mut client, &ping_frame).await.unwrap();
        client.flush().await.unwrap();
        let pong_frame = read_frame(&mut client).await.unwrap();
        assert_eq!(pong_frame.header.msg_type, MSG_PONG);
        let pong: PongMsg = serde_json::from_slice(&pong_frame.payload).unwrap();
        assert_eq!(pong.t0_mono_ns, p0);

        let gb = Frame::from_json(
            MSG_GOODBYE,
            FLAG_URGENT,
            3,
            &GoodbyeMsg {
                release: true,
                reason: "test".into(),
            },
        )
        .unwrap();
        write_frame(&mut client, &gb).await.unwrap();
        client.flush().await.unwrap();
        server_task.await.unwrap();
    }
}
