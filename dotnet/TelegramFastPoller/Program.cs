using System.Collections.Concurrent;
using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace TelegramFastPoller;

internal static class Program
{
    private static readonly object StdoutLock = new();

    private static void Emit(object obj)
    {
        var json = JsonSerializer.Serialize(obj);
        lock (StdoutLock)
        {
            Console.Out.WriteLine(json);
            Console.Out.Flush();
        }
    }

    private static string RedactToken(string text, string token)
        => string.IsNullOrEmpty(token) ? text : text.Replace(token, "***", StringComparison.Ordinal);

    private static SocketsHttpHandler CreateHandler() => new()
    {
        PooledConnectionLifetime = TimeSpan.FromMinutes(10),
        PooledConnectionIdleTimeout = TimeSpan.FromMinutes(5),
        KeepAlivePingPolicy = HttpKeepAlivePingPolicy.Always,
        KeepAlivePingDelay = TimeSpan.FromSeconds(20),
        KeepAlivePingTimeout = TimeSpan.FromSeconds(10),
        EnableMultipleHttp2Connections = true,
        ConnectTimeout = TimeSpan.FromSeconds(10),
        AutomaticDecompression = DecompressionMethods.All,
    };

    private static async Task<JsonNode?> CallTelegramJsonAsync(
        HttpClient client,
        string baseUrl,
        string method,
        string payloadJson,
        CancellationToken ct)
    {
        using var req = new HttpRequestMessage(HttpMethod.Post, $"{baseUrl}/{method}")
        {
            Version = HttpVersion.Version20,
            VersionPolicy = HttpVersionPolicy.RequestVersionOrLower,
            Content = new StringContent(payloadJson, Encoding.UTF8, "application/json"),
        };
        using var resp = await client.SendAsync(req, ct).ConfigureAwait(false);
        var body = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
        var node = JsonNode.Parse(body);
        if (!resp.IsSuccessStatusCode || node?["ok"]?.GetValue<bool>() != true)
        {
            throw new HttpRequestException($"Telegram {method} HTTP {(int)resp.StatusCode}: {body}");
        }
        return node["result"];
    }

    private static async Task<JsonNode?> SendPhotoMultipartAsync(
        HttpClient client,
        string baseUrl,
        string chatId,
        string caption,
        string photoPath,
        string? replyMarkupJson,
        CancellationToken ct)
    {
        using var form = new MultipartFormDataContent();
        form.Add(new StringContent(chatId, Encoding.UTF8), "chat_id");
        form.Add(new StringContent(caption, Encoding.UTF8), "caption");
        if (!string.IsNullOrEmpty(replyMarkupJson))
        {
            form.Add(new StringContent(replyMarkupJson, Encoding.UTF8), "reply_markup");
        }

        var bytes = await File.ReadAllBytesAsync(photoPath, ct).ConfigureAwait(false);
        var fileContent = new ByteArrayContent(bytes);
        var ext = Path.GetExtension(photoPath).ToLowerInvariant();
        var mime = ext == ".png" ? "image/png" : "image/jpeg";
        fileContent.Headers.ContentType = new MediaTypeHeaderValue(mime);
        form.Add(fileContent, "photo", Path.GetFileName(photoPath));

        using var req = new HttpRequestMessage(HttpMethod.Post, $"{baseUrl}/sendPhoto")
        {
            Version = HttpVersion.Version20,
            VersionPolicy = HttpVersionPolicy.RequestVersionOrLower,
            Content = form,
        };
        using var resp = await client.SendAsync(req, ct).ConfigureAwait(false);
        var body = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
        var node = JsonNode.Parse(body);
        if (!resp.IsSuccessStatusCode || node?["ok"]?.GetValue<bool>() != true)
        {
            throw new HttpRequestException($"Telegram sendPhoto HTTP {(int)resp.StatusCode}: {body}");
        }
        return node["result"];
    }

    public static async Task<int> Main(string[] args)
    {
        Console.InputEncoding = Encoding.UTF8;
        Console.OutputEncoding = Encoding.UTF8;

        var token = Environment.GetEnvironmentVariable("TELEGRAM_BOT_TOKEN") ?? "";
        var chatId = Environment.GetEnvironmentVariable("TELEGRAM_CHAT_ID") ?? "";
        var pollTimeout = int.TryParse(Environment.GetEnvironmentVariable("TG_POLL_TIMEOUT"), out var pt) ? pt : 25;
        long offset = long.TryParse(Environment.GetEnvironmentVariable("TG_OFFSET"), out var off) ? off : 0;

        if (string.IsNullOrWhiteSpace(token))
        {
            Emit(new { type = "fatal", error = "TELEGRAM_BOT_TOKEN is missing" });
            return 2;
        }

        var baseUrl = $"https://api.telegram.org/bot{token}";
        using var rpcHandler = CreateHandler();
        using var pollHandler = CreateHandler();
        using var rpcClient = new HttpClient(rpcHandler)
        {
            Timeout = TimeSpan.FromSeconds(40),
            DefaultRequestVersion = HttpVersion.Version20,
            DefaultVersionPolicy = HttpVersionPolicy.RequestVersionOrLower,
        };
        using var pollClient = new HttpClient(pollHandler)
        {
            Timeout = TimeSpan.FromSeconds(Math.Max(15, pollTimeout + 15)),
            DefaultRequestVersion = HttpVersion.Version20,
            DefaultVersionPolicy = HttpVersionPolicy.RequestVersionOrLower,
        };

        using var cts = new CancellationTokenSource();
        Console.CancelKeyPress += (_, e) =>
        {
            e.Cancel = true;
            cts.Cancel();
        };

        // Warm HTTP/2 TLS socket before emitting ready
        string botUsername = "";
        try
        {
            var me = await CallTelegramJsonAsync(rpcClient, baseUrl, "getMe", "{}", cts.Token).ConfigureAwait(false);
            botUsername = me?["username"]?.GetValue<string>() ?? "";
        }
        catch (Exception ex)
        {
            Emit(new { type = "warn", message = RedactToken(ex.Message, token) });
        }

        Emit(new { type = "ready", bot = botUsername, protocol = "http2" });

        // Dedicated non-blocking Telegram long-poll loop
        var pollTask = Task.Run(async () =>
        {
            while (!cts.IsCancellationRequested)
            {
                try
                {
                    var reqJson = JsonSerializer.Serialize(new
                    {
                        offset,
                        timeout = pollTimeout,
                        allowed_updates = new[] { "message", "callback_query" },
                    });
                    var res = await CallTelegramJsonAsync(pollClient, baseUrl, "getUpdates", reqJson, cts.Token).ConfigureAwait(false);
                    if (res is JsonArray arr)
                    {
                        foreach (var item in arr)
                        {
                            if (item is not JsonObject upd) continue;
                            var uid = upd["update_id"]?.GetValue<long>() ?? 0;
                            if (uid >= offset) offset = uid + 1;

                            // Instant HTTP/2 callback acknowledgment in parallel to Python processing
                            if (upd["callback_query"] is JsonObject cb)
                            {
                                var cbId = cb["id"]?.GetValue<string>();
                                var msgChatId = cb["message"]?["chat"]?["id"]?.ToString();
                                if (!string.IsNullOrEmpty(cbId) && !string.IsNullOrEmpty(chatId) && msgChatId == chatId)
                                {
                                    upd["_pre_answered"] = true;
                                    _ = Task.Run(async () =>
                                    {
                                        try
                                        {
                                            var ackJson = JsonSerializer.Serialize(new { callback_query_id = cbId });
                                            await CallTelegramJsonAsync(rpcClient, baseUrl, "answerCallbackQuery", ackJson, cts.Token).ConfigureAwait(false);
                                        }
                                        catch
                                        {
                                            // Best-effort fast ack
                                        }
                                    }, cts.Token);
                                }
                            }

                            Emit(new { type = "update", update = upd });
                        }
                    }
                }
                catch (OperationCanceledException) when (cts.IsCancellationRequested)
                {
                    break;
                }
                catch (Exception ex)
                {
                    Emit(new { type = "error", message = RedactToken(ex.Message, token) });
                    try { await Task.Delay(1000, cts.Token).ConfigureAwait(false); } catch { break; }
                }
            }
        }, cts.Token);

        // Concurrent stdin JSON-line RPC handler
        var inflight = new ConcurrentBag<Task>();
        try
        {
            while (!cts.IsCancellationRequested)
            {
                var line = await Console.In.ReadLineAsync(cts.Token).ConfigureAwait(false);
                if (line is null) break;
                if (string.IsNullOrWhiteSpace(line)) continue;

                JsonObject? cmd;
                try
                {
                    cmd = JsonNode.Parse(line) as JsonObject;
                }
                catch
                {
                    continue;
                }
                if (cmd is null) continue;

                var method = cmd["method"]?.GetValue<string>() ?? "";
                if (method == "quit")
                {
                    cts.Cancel();
                    break;
                }

                var reqId = cmd["id"]?.GetValue<string>() ?? "";
                var t = Task.Run(async () =>
                {
                    try
                    {
                        JsonNode? result;
                        if (method == "call_json")
                        {
                            var apiMethod = cmd["api_method"]?.GetValue<string>() ?? "";
                            var payloadJson = cmd["payload"]?.ToJsonString() ?? "{}";
                            result = await CallTelegramJsonAsync(rpcClient, baseUrl, apiMethod, payloadJson, cts.Token).ConfigureAwait(false);
                        }
                        else if (method == "send_photo")
                        {
                            var targetChat = cmd["chat_id"]?.GetValue<string>() ?? chatId;
                            var caption = cmd["caption"]?.GetValue<string>() ?? "";
                            var photoPath = cmd["photo_path"]?.GetValue<string>() ?? "";
                            var markupJson = cmd["reply_markup"]?.ToJsonString();
                            result = await SendPhotoMultipartAsync(rpcClient, baseUrl, targetChat, caption, photoPath, markupJson, cts.Token).ConfigureAwait(false);
                        }
                        else
                        {
                            throw new InvalidOperationException($"Unknown bridge method: {method}");
                        }
                        Emit(new { type = "rpc", id = reqId, ok = true, result });
                    }
                    catch (Exception ex)
                    {
                        Emit(new { type = "rpc", id = reqId, ok = false, error = RedactToken(ex.Message, token) });
                    }
                }, cts.Token);
                inflight.Add(t);
            }
        }
        catch (OperationCanceledException)
        {
        }

        cts.Cancel();
        try { await pollTask.ConfigureAwait(false); } catch { }
        return 0;
    }
}
