//! Minimal blocking HTTP client over WinHTTP for talking to the local Zoro brain.
//!
//! No extra crates: WinHTTP ships with Windows and handles HTTP/1.1 + TLS. Requests are
//! only made to the configured brain URL (loopback by default); no proxy is used so a
//! system proxy can never intercept the auth token.

use std::ffi::c_void;
use std::mem::size_of;
use std::ptr::{null, null_mut};
use windows_sys::Win32::Networking::WinHttp::{
    WinHttpCloseHandle, WinHttpConnect, WinHttpOpen, WinHttpOpenRequest, WinHttpQueryHeaders,
    WinHttpReadData, WinHttpReceiveResponse, WinHttpSendRequest, WinHttpSetTimeouts,
    WINHTTP_ACCESS_TYPE_NO_PROXY, WINHTTP_FLAG_SECURE, WINHTTP_QUERY_FLAG_NUMBER,
    WINHTTP_QUERY_STATUS_CODE,
};

/// Responses larger than this are treated as an error (the brain only returns small JSON).
const MAX_RESPONSE_BYTES: usize = 4 * 1024 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HttpResponse {
    pub status: u16,
    pub body: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedUrl {
    pub secure: bool,
    pub host: String,
    pub port: u16,
    /// Path plus optional query string, always starting with `/`.
    pub path: String,
}

/// Parse an absolute `http://` or `https://` URL into host, port and request path.
pub fn parse_url(url: &str) -> Result<ParsedUrl, String> {
    let trimmed = url.trim();
    let (secure, rest) = if let Some(rest) = trimmed.strip_prefix("https://") {
        (true, rest)
    } else if let Some(rest) = trimmed.strip_prefix("http://") {
        (false, rest)
    } else {
        return Err(format!(
            "unsupported URL (expected http:// or https://): {trimmed:?}"
        ));
    };
    let (authority, path) = match rest.find(['/', '?', '#']) {
        Some(idx) if rest.as_bytes()[idx] == b'/' => (&rest[..idx], &rest[idx..]),
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, "/"),
    };
    let path = match path.find('#') {
        Some(idx) => &path[..idx],
        None => path,
    };
    if authority.is_empty() {
        return Err("URL is missing a host".to_string());
    }
    let default_port = if secure { 443 } else { 80 };
    let (host, port) = if let Some(stripped) = authority.strip_prefix('[') {
        // IPv6 literal: [::1] or [::1]:port
        let end = stripped
            .find(']')
            .ok_or_else(|| "URL has an unterminated IPv6 host".to_string())?;
        let host = &stripped[..end];
        let after = &stripped[end + 1..];
        let port = match after.strip_prefix(':') {
            Some(p) => p.parse::<u16>().map_err(|_| invalid_port(p))?,
            None if after.is_empty() => default_port,
            None => return Err("URL has an invalid authority".to_string()),
        };
        (host.to_string(), port)
    } else if let Some((h, p)) = authority.rsplit_once(':') {
        if p.is_empty() {
            (h.to_string(), default_port)
        } else {
            (
                h.to_string(),
                p.parse::<u16>().map_err(|_| invalid_port(p))?,
            )
        }
    } else {
        (authority.to_string(), default_port)
    };
    if host.is_empty() {
        return Err("URL is missing a host".to_string());
    }
    if port == 0 {
        return Err("URL port must be between 1 and 65535".to_string());
    }
    let path = if path.is_empty() {
        "/".to_string()
    } else if path.starts_with('/') {
        path.to_string()
    } else {
        format!("/{path}")
    };
    Ok(ParsedUrl {
        secure,
        host,
        port,
        path,
    })
}

fn invalid_port(p: &str) -> String {
    format!("URL has an invalid port: {p:?}")
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

/// RAII wrapper around a WinHTTP handle.
struct Handle(*mut c_void);

impl Drop for Handle {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                WinHttpCloseHandle(self.0);
            }
        }
    }
}

fn last_error(what: &str) -> String {
    format!("{what} failed ({})", std::io::Error::last_os_error())
}

/// Perform one HTTP request. `token`, when present, is sent as `Authorization: Bearer`.
pub fn request(
    method: &str,
    url: &str,
    token: Option<&str>,
    body: Option<&str>,
    timeout_ms: i32,
) -> Result<HttpResponse, String> {
    let parsed = parse_url(url)?;
    let agent = wide("ZoroCompanion/1.0");
    let session_raw = unsafe {
        WinHttpOpen(
            agent.as_ptr(),
            WINHTTP_ACCESS_TYPE_NO_PROXY,
            null(),
            null(),
            0,
        )
    };
    if session_raw.is_null() {
        return Err(last_error("WinHttpOpen"));
    }
    let session = Handle(session_raw);
    let connect_timeout = timeout_ms.clamp(500, 10_000);
    unsafe {
        WinHttpSetTimeouts(
            session.0,
            connect_timeout,
            connect_timeout,
            timeout_ms,
            timeout_ms,
        );
    }

    let host_w = wide(&parsed.host);
    let connect_raw = unsafe { WinHttpConnect(session.0, host_w.as_ptr(), parsed.port, 0) };
    if connect_raw.is_null() {
        return Err(last_error("WinHttpConnect"));
    }
    let connect = Handle(connect_raw);

    let verb_w = wide(method);
    let path_w = wide(&parsed.path);
    let flags = if parsed.secure {
        WINHTTP_FLAG_SECURE
    } else {
        0
    };
    let request_raw = unsafe {
        WinHttpOpenRequest(
            connect.0,
            verb_w.as_ptr(),
            path_w.as_ptr(),
            null(),
            null(),
            null(),
            flags,
        )
    };
    if request_raw.is_null() {
        return Err(last_error("WinHttpOpenRequest"));
    }
    let req = Handle(request_raw);

    let mut headers = String::from("Accept: application/json\r\n");
    if body.is_some() {
        headers.push_str("Content-Type: application/json\r\n");
    }
    if let Some(t) = token.map(str::trim).filter(|t| !t.is_empty()) {
        if t.contains(['\r', '\n']) {
            return Err("auth token contains invalid characters".to_string());
        }
        headers.push_str(&format!("Authorization: Bearer {t}\r\n"));
    }
    let headers_w = wide(&headers);
    let body_bytes: &[u8] = body.map(str::as_bytes).unwrap_or(&[]);
    let body_ptr = if body_bytes.is_empty() {
        null()
    } else {
        body_bytes.as_ptr() as *const c_void
    };
    let sent = unsafe {
        WinHttpSendRequest(
            req.0,
            headers_w.as_ptr(),
            u32::MAX, // -1L: header length is computed from the NUL terminator
            body_ptr,
            body_bytes.len() as u32,
            body_bytes.len() as u32,
            0,
        )
    };
    if sent == 0 {
        return Err(last_error("WinHttpSendRequest"));
    }
    if unsafe { WinHttpReceiveResponse(req.0, null_mut()) } == 0 {
        return Err(last_error("WinHttpReceiveResponse"));
    }

    let mut status: u32 = 0;
    let mut status_len = size_of::<u32>() as u32;
    let ok = unsafe {
        WinHttpQueryHeaders(
            req.0,
            WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
            null(),
            &mut status as *mut u32 as *mut c_void,
            &mut status_len,
            null_mut(),
        )
    };
    if ok == 0 {
        return Err(last_error("WinHttpQueryHeaders"));
    }

    let mut out: Vec<u8> = Vec::new();
    loop {
        let mut buf = [0u8; 8192];
        let mut read: u32 = 0;
        let got = unsafe {
            WinHttpReadData(
                req.0,
                buf.as_mut_ptr() as *mut c_void,
                buf.len() as u32,
                &mut read,
            )
        };
        if got == 0 {
            return Err(last_error("WinHttpReadData"));
        }
        if read == 0 {
            break;
        }
        out.extend_from_slice(&buf[..read as usize]);
        if out.len() > MAX_RESPONSE_BYTES {
            return Err("the brain response was too large".to_string());
        }
    }
    Ok(HttpResponse {
        status: status as u16,
        body: String::from_utf8_lossy(&out).into_owned(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_url_defaults() {
        assert_eq!(
            parse_url("http://127.0.0.1:7790"),
            Ok(ParsedUrl {
                secure: false,
                host: "127.0.0.1".into(),
                port: 7790,
                path: "/".into(),
            })
        );
        assert_eq!(
            parse_url(" https://brain.example.com/v1/tasks?x=1#frag "),
            Ok(ParsedUrl {
                secure: true,
                host: "brain.example.com".into(),
                port: 443,
                path: "/v1/tasks?x=1".into(),
            })
        );
        assert_eq!(
            parse_url("http://localhost"),
            Ok(ParsedUrl {
                secure: false,
                host: "localhost".into(),
                port: 80,
                path: "/".into(),
            })
        );
        assert_eq!(
            parse_url("http://[::1]:7790/v1/health").unwrap(),
            ParsedUrl {
                secure: false,
                host: "::1".into(),
                port: 7790,
                path: "/v1/health".into(),
            }
        );
        // "http://host?x=1" has an empty path, which defaults to "/".
        assert_eq!(parse_url("http://host?x=1").unwrap().path, "/?x=1");
    }

    #[test]
    fn parse_url_rejects_bad_input() {
        for bad in [
            "",
            "127.0.0.1:7790",
            "ftp://host/",
            "http://",
            "http://host:notaport/",
            "http://host:0/",
            "http://host:99999/",
            "http://[::1/",
            "http://[::1]junk/",
        ] {
            assert!(parse_url(bad).is_err(), "expected error for {bad:?}");
        }
    }

    #[test]
    fn request_rejects_bad_urls_and_tokens_before_any_io() {
        let err = request("GET", "ftp://x/", None, None, 1000).unwrap_err();
        assert!(err.contains("unsupported URL"), "{err}");
        let err = request("GET", "http://127.0.0.1:7790/", Some("a\r\nb"), None, 1000).unwrap_err();
        assert!(err.contains("token"), "{err}");
    }

    #[test]
    fn request_to_closed_port_fails_cleanly() {
        // Port 1 on loopback is not listening: WinHTTP must return an error, not hang.
        let err = request("GET", "http://127.0.0.1:1/health", None, None, 700);
        assert!(err.is_err());
    }
}
