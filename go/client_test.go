package airforce

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const completionJSON = `{"id":"cmpl_1","object":"chat.completion","created":0,"model":"claude-opus-4.8",` +
	`"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}]}`

func newTestClient(t *testing.T, handler http.HandlerFunc, opts ...Option) *Client {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	return New(append([]Option{WithBaseURL(srv.URL)}, opts...)...)
}

func TestChatCreate(t *testing.T) {
	var gotAuth, gotPath string
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("authorization")
		gotPath = r.URL.Path
		w.Header().Set("content-type", "application/json")
		w.Write([]byte(completionJSON))
	}, WithAPIKey("sk-air-test"))

	res, err := client.Chat.Create(context.Background(), ChatCompletionParams{
		Model:    "claude-opus-4.8",
		Messages: []ChatMessage{{Role: "user", Content: "hello"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.Choices[0].Message.Content != "hi" {
		t.Fatalf("content = %q", res.Choices[0].Message.Content)
	}
	if gotAuth != "Bearer sk-air-test" {
		t.Fatalf("auth = %q", gotAuth)
	}
	if gotPath != "/v1/chat/completions" {
		t.Fatalf("path = %q", gotPath)
	}
}

func TestMissingCredential(t *testing.T) {
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {})
	_, err := client.Chat.Create(context.Background(), ChatCompletionParams{Model: "m", Messages: []ChatMessage{{Role: "user", Content: "x"}}})
	if !errors.Is(err, ErrMissingCredential) {
		t.Fatalf("expected ErrMissingCredential, got %v", err)
	}
}

func TestSessionEndpointRequiresSessionToken(t *testing.T) {
	// Account.Me is a session endpoint; an API key must NOT be substituted.
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte("{}"))
	}, WithAPIKey("sk-air-test"))
	_, err := client.Account.Me(context.Background())
	if !errors.Is(err, ErrMissingCredential) {
		t.Fatalf("expected ErrMissingCredential, got %v", err)
	}
}

func TestPublicEndpointHasNoAuth(t *testing.T) {
	var hadAuth bool
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		hadAuth = r.Header.Get("authorization") != ""
		w.Write([]byte(`{"object":"list","data":[]}`))
	})
	if _, err := client.Models.List(context.Background(), false); err != nil {
		t.Fatal(err)
	}
	if hadAuth {
		t.Fatal("public endpoint should not send authorization")
	}
}

func TestRetryOn429(t *testing.T) {
	n := 0
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		n++
		if n == 1 {
			w.Header().Set("retry-after", "0")
			w.WriteHeader(http.StatusTooManyRequests)
			w.Write([]byte(`{"error":"slow"}`))
			return
		}
		w.Write([]byte(completionJSON))
	}, WithAPIKey("sk-air-test"))

	res, err := client.Chat.Create(context.Background(), ChatCompletionParams{Model: "m", Messages: []ChatMessage{{Role: "user", Content: "x"}}})
	if err != nil {
		t.Fatal(err)
	}
	if res.ID != "cmpl_1" || n != 2 {
		t.Fatalf("id=%q calls=%d", res.ID, n)
	}
}

func TestErrorMapping(t *testing.T) {
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusPaymentRequired)
		w.Write([]byte(`{"error":{"message":"no balance","code":"insufficient_balance"}}`))
	}, WithAPIKey("sk-air-test"))

	_, err := client.Chat.Create(context.Background(), ChatCompletionParams{Model: "m", Messages: []ChatMessage{{Role: "user", Content: "x"}}})
	var apiErr *APIError
	if !errors.As(err, &apiErr) {
		t.Fatalf("expected *APIError, got %v", err)
	}
	if apiErr.Status != 402 || !apiErr.IsInsufficientBalance() || apiErr.Code != "insufficient_balance" {
		t.Fatalf("got %+v", apiErr)
	}
}

func TestStreaming(t *testing.T) {
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("content-type", "text/event-stream")
		fl, _ := w.(http.Flusher)
		for _, chunk := range []string{
			`data: {"choices":[{"index":0,"delta":{"content":"he"},"finish_reason":null}]}` + "\n\n",
			`data: {"choices":[{"index":0,"delta":{"content":"llo"},"finish_reason":"stop"}]}` + "\n\n",
			"data: [DONE]\n\n",
		} {
			w.Write([]byte(chunk))
			if fl != nil {
				fl.Flush()
			}
		}
	}, WithAPIKey("sk-air-test"))

	stream, err := client.Chat.CreateStream(context.Background(), ChatCompletionParams{Model: "m", Messages: []ChatMessage{{Role: "user", Content: "x"}}})
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()
	text := ""
	for stream.Next() {
		for _, c := range stream.Current().Choices {
			text += c.Delta.Content
		}
	}
	if err := stream.Err(); err != nil {
		t.Fatal(err)
	}
	if text != "hello" {
		t.Fatalf("text = %q", text)
	}
}

func TestParseErrorFlat(t *testing.T) {
	apiErr := parseAPIError(400, []byte(`{"error":"bad thing"}`), http.Header{})
	if apiErr.Message != "bad thing" {
		t.Fatalf("message = %q", apiErr.Message)
	}
	// sanity: ensure JSON helper compiles against encoding/json
	_ = json.Marshal
}

func TestEmbeddingsCreate(t *testing.T) {
	var gotAuth, gotPath string
	var gotBody map[string]any
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("authorization")
		gotPath = r.URL.Path
		json.NewDecoder(r.Body).Decode(&gotBody)
		w.Header().Set("content-type", "application/json")
		w.Write([]byte(`{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}],` +
			`"model":"text-embedding-3-small","usage":{"prompt_tokens":2,"total_tokens":2}}`))
	}, WithAPIKey("sk-air-test"))

	res, err := client.Embeddings.Create(context.Background(), EmbeddingsParams{
		Model: "text-embedding-3-small",
		Input: "hello world",
	})
	if err != nil {
		t.Fatal(err)
	}
	if gotPath != "/v1/embeddings" || gotAuth != "Bearer sk-air-test" {
		t.Fatalf("path=%q auth=%q", gotPath, gotAuth)
	}
	if gotBody["input"] != "hello world" {
		t.Fatalf("input = %v", gotBody["input"])
	}
	if len(res.Data) != 1 || res.Data[0].Object != "embedding" {
		t.Fatalf("data = %+v", res.Data)
	}
	if res.Usage == nil || res.Usage.PromptTokens != 2 || res.Usage.TotalTokens != 2 {
		t.Fatalf("usage = %+v", res.Usage)
	}
}

func TestImagesEditSendsMultipart(t *testing.T) {
	var gotPath string
	var images, masks []string
	var prompt, n string
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		if err := r.ParseMultipartForm(1 << 20); err != nil {
			t.Errorf("parse: %v", err)
		}
		for _, fh := range r.MultipartForm.File["image"] {
			images = append(images, fh.Filename)
		}
		for _, fh := range r.MultipartForm.File["mask"] {
			masks = append(masks, fh.Filename)
		}
		prompt, n = r.FormValue("prompt"), r.FormValue("n")
		w.Header().Set("content-type", "application/json")
		w.Write([]byte(`{"created":1,"data":[{"url":"https://example.com/o.png"}]}`))
	}, WithAPIKey("sk-air-test"))

	res, err := client.Images.Edit(context.Background(), ImageEditParams{
		Model:  "img-1",
		Prompt: "add a hat",
		Images: []ImageFile{{"a.png", []byte("1")}, {"b.png", []byte("2")}},
		Mask:   &ImageFile{"m.png", []byte("3")},
		N:      1,
	})
	if err != nil {
		t.Fatal(err)
	}
	if gotPath != "/v1/images/edits" || prompt != "add a hat" || n != "1" {
		t.Fatalf("path=%q prompt=%q n=%q", gotPath, prompt, n)
	}
	if strings.Join(images, ",") != "a.png,b.png" || strings.Join(masks, ",") != "m.png" {
		t.Fatalf("images=%v masks=%v", images, masks)
	}
	if len(res.Data) != 1 || res.Data[0].URL != "https://example.com/o.png" {
		t.Fatalf("data = %+v", res.Data)
	}
}

func TestAudioTranslationsSendsMultipart(t *testing.T) {
	var gotPath, gotAuth, gotModel, gotFmt, gotFilename string
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotAuth = r.Header.Get("Authorization")
		if err := r.ParseMultipartForm(1 << 20); err != nil {
			t.Errorf("parse: %v", err)
		}
		gotModel = r.FormValue("model")
		gotFmt = r.FormValue("response_format")
		if files := r.MultipartForm.File["file"]; len(files) > 0 {
			gotFilename = files[0].Filename
		}
		w.Header().Set("content-type", "application/json")
		w.Write([]byte(`{"text":"Hello, world."}`))
	}, WithAPIKey("sk-air-test"))

	res, err := client.Audio.Translations(context.Background(), "whisper-1", []byte("MP3"), "clip.mp3", map[string]string{
		"response_format": "json",
	})
	if err != nil {
		t.Fatal(err)
	}
	if gotPath != "/v1/audio/translations" || gotAuth != "Bearer sk-air-test" {
		t.Fatalf("path=%q auth=%q", gotPath, gotAuth)
	}
	if gotModel != "whisper-1" || gotFmt != "json" || gotFilename != "clip.mp3" {
		t.Fatalf("model=%q fmt=%q file=%q", gotModel, gotFmt, gotFilename)
	}
	if res["text"] != "Hello, world." {
		t.Fatalf("res = %+v", res)
	}
}

func TestModelsRetrieveKeepsSlashes(t *testing.T) {
	var gotPath, gotAuth string
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.EscapedPath()
		gotAuth = r.Header.Get("authorization")
		w.Header().Set("content-type", "application/json")
		w.Write([]byte(`{"id":"BAAI/bge-reranker-v2-m3","object":"model"}`))
	}, WithAPIKey("sk-air-test"))

	m, err := client.Models.Retrieve(context.Background(), "BAAI/bge-reranker-v2-m3")
	if err != nil {
		t.Fatal(err)
	}
	if gotPath != "/v1/models/BAAI/bge-reranker-v2-m3" || gotAuth != "" {
		t.Fatalf("path=%q auth=%q", gotPath, gotAuth)
	}
	if m.ID != "BAAI/bge-reranker-v2-m3" {
		t.Fatalf("model = %+v", m)
	}
}

func TestModelPathEscapesEachSegment(t *testing.T) {
	if got := modelPath("org/odd id?#%"); got != "/v1/models/org/odd%20id%3F%23%25" {
		t.Fatalf("modelPath = %q", got)
	}
}

func TestRerankCreate(t *testing.T) {
	var gotAuth, gotPath string
	var gotBody map[string]any
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("authorization")
		gotPath = r.URL.Path
		json.NewDecoder(r.Body).Decode(&gotBody)
		w.Header().Set("content-type", "application/json")
		w.Write([]byte(`{"results":[{"index":1,"relevance_score":0.97},{"index":0,"relevance_score":0.08}],` +
			`"usage":{"total_tokens":64}}`))
	}, WithAPIKey("sk-air-test"))

	topN, returnDocs := 1, false
	res, err := client.Rerank.Create(context.Background(), RerankParams{
		Model:           "rerank-1",
		Query:           "rotate a key",
		Documents:       []any{"a", map[string]any{"text": "b"}},
		TopN:            &topN,
		ReturnDocuments: &returnDocs,
	})
	if err != nil {
		t.Fatal(err)
	}
	if gotPath != "/v1/rerank" || gotAuth != "Bearer sk-air-test" {
		t.Fatalf("path=%q auth=%q", gotPath, gotAuth)
	}
	if gotBody["query"] != "rotate a key" || gotBody["top_n"] != float64(1) {
		t.Fatalf("body = %v", gotBody)
	}
	if v, ok := gotBody["return_documents"]; !ok || v != false {
		t.Fatalf("explicit return_documents=false not sent: %v", gotBody)
	}
	if _, ok := gotBody["max_chunks_per_doc"]; ok {
		t.Fatalf("unset max_chunks_per_doc was sent: %v", gotBody)
	}
	if len(res.Results) != 2 || res.Results[0].Index != 1 || res.Results[0].RelevanceScore != 0.97 {
		t.Fatalf("results = %+v", res.Results)
	}
	if res.Usage["total_tokens"] != float64(64) {
		t.Fatalf("usage = %v", res.Usage)
	}
	if !strings.Contains(string(res.Raw), `"relevance_score":0.97`) {
		t.Fatalf("raw body not kept: %s", res.Raw)
	}
}

func TestOrgMembers(t *testing.T) {
	var gotAuth, gotPath string
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("authorization")
		gotPath = r.URL.Path
		w.Write([]byte(`{"members":[{"user_id":7,"username":"pilot","role":"owner","status":"active"}]}`))
	}, WithSessionToken("jwt-test"))

	members, err := client.Org.Members(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if gotPath != "/api/org/members" || gotAuth != "Bearer jwt-test" {
		t.Fatalf("path=%q auth=%q", gotPath, gotAuth)
	}
	if len(members) != 1 || members[0]["role"] != "owner" {
		t.Fatalf("members = %+v", members)
	}
}

func TestNotificationsList(t *testing.T) {
	var gotPath, gotLimit, gotBefore string
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotLimit = r.URL.Query().Get("limit")
		gotBefore = r.URL.Query().Get("before")
		w.Write([]byte(`{"items":[{"id":"n_1","kind":"price_drop","created_at":"2026-07-01T00:00:00Z"}],"unread":3}`))
	}, WithSessionToken("jwt-test"))

	res, err := client.Notifications.List(context.Background(), 10, "2026-07-02T00:00:00Z")
	if err != nil {
		t.Fatal(err)
	}
	if gotPath != "/api/me/notifications" || gotLimit != "10" || gotBefore != "2026-07-02T00:00:00Z" {
		t.Fatalf("path=%q limit=%q before=%q", gotPath, gotLimit, gotBefore)
	}
	items, ok := res["items"].([]any)
	if !ok || len(items) != 1 || res["unread"] != float64(3) {
		t.Fatalf("res = %+v", res)
	}
}

func TestAccountClose(t *testing.T) {
	var gotMethod, gotPath string
	var gotBody map[string]any
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotMethod = r.Method
		gotPath = r.URL.Path
		json.NewDecoder(r.Body).Decode(&gotBody)
		w.Write([]byte(`{"closed":true}`))
	}, WithSessionToken("jwt-test"))

	res, err := client.Account.CloseAccount(context.Background(), "hunter2", "123456", true)
	if err != nil {
		t.Fatal(err)
	}
	if gotMethod != http.MethodDelete || gotPath != "/api/me/account" {
		t.Fatalf("method=%q path=%q", gotMethod, gotPath)
	}
	if gotBody["password"] != "hunter2" || gotBody["totp_code"] != "123456" || gotBody["forfeit_balance_ack"] != true {
		t.Fatalf("body = %+v", gotBody)
	}
	if res["closed"] != true {
		t.Fatalf("res = %+v", res)
	}
}

func TestThreeDContent(t *testing.T) {
	var gotPath string
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		w.Header().Set("content-type", "model/gltf-binary")
		w.Write([]byte("glTF-bytes"))
	}, WithAPIKey("sk-air-test"))

	data, err := client.ThreeD.Content(context.Background(), "task_1")
	if err != nil {
		t.Fatal(err)
	}
	if gotPath != "/v1/3d/tasks/task_1/content" {
		t.Fatalf("path = %q", gotPath)
	}
	if string(data) != "glTF-bytes" {
		t.Fatalf("data = %q", data)
	}
}

func TestDotSegmentIsRefusedBeforeAnythingIsSent(t *testing.T) {
	var paths []string
	client := newTestClient(t, func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		w.Header().Set("content-type", "application/json")
		w.Write([]byte(`{}`))
	}, WithAPIKey("sk-air-test"))

	for _, id := range []string{".", ".."} {
		if err := client.Keys.Delete(context.Background(), id); err == nil {
			t.Fatalf("id %q was accepted", id)
		}
	}
	if len(paths) != 0 {
		t.Fatalf("sent %v", paths)
	}
	if err := client.Keys.Delete(context.Background(), "..."); err != nil {
		t.Fatal(err)
	}
	if len(paths) != 1 || paths[0] != "/v1/keys/..." {
		t.Fatalf("sent %v", paths)
	}
}
