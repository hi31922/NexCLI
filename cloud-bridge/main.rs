//! Private stdio adapter between NexCLI and the native Codex Cloud client.
//! Built inside the pinned upstream workspace so sign-in, policy checks, and
//! transport all come from the same release of Codex as the terminal client.
#[path = "nexcli-cloud/cloud_config.rs"]
mod cloud_config;

use anyhow::Result;
use codex_app_server_client::{
    AppServerClient, AppServerEvent, AppServerRequestHandle, cloud_backend,
};
use codex_app_server_protocol::ClientRequest;
use codex_login::default_client::{set_default_client_residency_requirement, set_default_originator};
use serde_json::{Value, json};
use std::io::{self, Write};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::time::{Duration, timeout};

async fn connect() -> Result<AppServerClient> {
    let _ = set_default_originator("nexcli".to_owned());
    let config = cloud_config::load_config(&Default::default(), Default::default()).await?;
    set_default_client_residency_requirement(config.enforce_residency.value());
    cloud_backend::connect_cli(
        &config,
        Default::default(),
        false,
        codex_cloud_config::managed_config_bundle_loader_for_auth,
    )
    .await
    .map_err(|error| anyhow::anyhow!("{error}"))
}

fn emit(value: Value) -> Result<()> {
    let mut output = io::stdout().lock();
    serde_json::to_writer(&mut output, &value)?;
    output.write_all(b"\n")?;
    output.flush()?;
    Ok(())
}

fn error(id: &Value, code: i64, message: &str) -> Value {
    json!({"id": id, "error": {"code": code, "message": message}})
}

async fn request(handle: &AppServerRequestHandle, msg: Value) -> Value {
    let id = msg["id"].clone();
    let Ok(request) = serde_json::from_value::<ClientRequest>(msg) else {
        return error(&id, -32602, "Invalid Cloud request.");
    };
    let seconds = match &request {
        ClientRequest::ThreadList { .. }
        | ClientRequest::ThreadItemsList { .. }
        | ClientRequest::ThreadTurnsList { .. }
        | ClientRequest::ModelList { .. } => 30,
        ClientRequest::ThreadResume { .. }
        | ClientRequest::ThreadStart { .. }
        | ClientRequest::TurnStart { .. }
        | ClientRequest::TurnInterrupt { .. } => 155,
        _ => return error(&id, -32601, "Unsupported Cloud operation."),
    };
    let AppServerRequestHandle::Cloud(cloud) = handle else {
        return error(&id, -32000, "Cloud is unavailable.");
    };
    if !cloud.preview_login_is_current().await {
        return error(&id, -32001, "ChatGPT sign-in changed. Reconnect to Cloud.");
    }
    let result = timeout(Duration::from_secs(seconds), handle.request(request)).await;
    if !cloud.preview_login_is_current().await {
        return error(&id, -32001, "ChatGPT sign-in changed. Reconnect to Cloud.");
    }
    match result {
        Ok(Ok(Ok(value))) => json!({"id":id, "result":value}),
        Ok(Ok(Err(reason))) => error(&id, reason.code, &reason.message),
        Ok(Err(reason)) => error(&id, -32000, &reason.to_string()),
        Err(_) => error(&id, -32000, "Cloud timed out. Refresh before retrying."),
    }
}

#[tokio::main(worker_threads = 2)]
async fn main() -> Result<()> {
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    let Some(line) = lines.next_line().await? else { return Ok(()) };
    let init: Value = serde_json::from_str(&line)?;
    if init["method"] != "initialize" {
        return Ok(());
    }
    let mut client = match connect().await {
        Ok(client) => client,
        Err(reason) => return emit(error(&init["id"], -32000, &reason.to_string())),
    };
    let handle = client.request_handle();
    let AppServerRequestHandle::Cloud(cloud) = &handle else {
        return emit(error(&init["id"], -32000, "Cloud is unavailable."));
    };
    let (user, account) = cloud.viewer().unwrap_or_default();
    emit(json!({"id": init["id"], "result": {"userId":user, "accountId":account}}))?;

    // Codex buffers events during a request. Emit the reply first so NexCLI
    // can bind the returned turn ID before processing the first text delta.
    loop {
        tokio::select! {
            line = lines.next_line() => {
                let Some(line) = line? else { break };
                let msg: Value = serde_json::from_str(&line)?;
                if msg.get("id").is_some() {
                    emit(request(&handle, msg).await)?;
                }
            }
            event = client.next_event() => match event {
                Some(AppServerEvent::ServerNotification(n)) => emit(serde_json::to_value(n)?)?,
                Some(AppServerEvent::CloudInventoryChanged(_)) =>
                    emit(json!({"method":"cloud/changed"}))?,
                Some(AppServerEvent::ThreadStreamDisconnected(info)) =>
                    emit(json!({"method":"cloud/streamLost", "params":info}))?,
                Some(AppServerEvent::ThreadStreamReconnected(thread_id)) =>
                    emit(json!({"method":"cloud/reconnected", "params":{"threadId":thread_id}}))?,
                Some(AppServerEvent::ServerRequest(_)) =>
                    emit(json!({"method":"cloud/needsAttention"}))?,
                Some(AppServerEvent::Lagged { .. } | AppServerEvent::Disconnected { .. }) | None => break,
            }
        }
    }
    let _ = client.shutdown().await;
    Ok(())
}
