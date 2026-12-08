#!/bin/bash
# SC Agent 服务器测试脚本
# 用法: bash tests/test_agent.sh [host:port]

BASE_URL="${1:-http://127.0.0.1:8200}"
PASS=0
FAIL=0

green() { echo -e "\033[32m✓ $1\033[0m"; }
red() { echo -e "\033[31m✗ $1\033[0m"; }

echo "========================================="
echo "  SC Agent 测试套件"
echo "  Target: $BASE_URL"
echo "========================================="
echo ""

# Test 1: Health Check
echo "--- Test 1: 健康检查 ---"
RESP=$(curl -s -o /dev/null -w "%{http_code}" "$BASE_URL/health")
if [ "$RESP" = "200" ]; then
    green "Health check 返回 200"
    PASS=$((PASS+1))
else
    red "Health check 失败 (HTTP $RESP)"
    FAIL=$((FAIL+1))
fi
echo ""

# Test 2: 基础对话
echo "--- Test 2: 基础对话 ---"
RESP=$(curl -s -X POST "$BASE_URL/chat" \
    -H "Content-Type: application/json" \
    -d '{"message": "你好，请用一句话介绍你自己"}')
echo "响应: $RESP"
if echo "$RESP" | python3 -c "import sys,json; d=json.load(sys.stdin); assert d.get('reply') and d.get('thread_id')" 2>/dev/null; then
    green "基础对话正常，返回了 reply 和 thread_id"
    PASS=$((PASS+1))
else
    red "基础对话异常"
    FAIL=$((FAIL+1))
fi
echo ""

# Test 3: 多轮对话（同一 thread_id）
echo "--- Test 3: 多轮对话记忆 ---"
THREAD_ID=$(echo "$RESP" | python3 -c "import sys,json; print(json.load(sys.stdin)['thread_id'])" 2>/dev/null)
if [ -n "$THREAD_ID" ]; then
    RESP2=$(curl -s -X POST "$BASE_URL/chat" \
        -H "Content-Type: application/json" \
        -d "{\"message\": \"我刚才说了什么？\", \"thread_id\": \"$THREAD_ID\"}")
    echo "响应: $RESP2"
    if echo "$RESP2" | python3 -c "import sys,json; d=json.load(sys.stdin); assert d.get('reply')" 2>/dev/null; then
        green "多轮对话正常"
        PASS=$((PASS+1))
    else
        red "多轮对话异常"
        FAIL=$((FAIL+1))
    fi
else
    red "无法获取 thread_id，跳过多轮测试"
    FAIL=$((FAIL+1))
fi
echo ""

# Test 4: 工具调用 - 计算器
echo "--- Test 4: 工具调用（计算器） ---"
RESP=$(curl -s -X POST "$BASE_URL/chat" \
    -H "Content-Type: application/json" \
    -d '{"message": "请帮我计算 123 * 456 等于多少"}')
echo "响应: $RESP"
REPLY=$(echo "$RESP" | python3 -c "import sys,json; print(json.load(sys.stdin).get('reply',''))" 2>/dev/null)
if echo "$REPLY" | grep -qE "56.?088"; then
    green "计算器工具调用正确 (123*456=56088)"
    PASS=$((PASS+1))
else
    red "计算器结果未包含 56088（可能工具未被调用）"
    FAIL=$((FAIL+1))
fi
echo ""

# Test 5: 错误处理 - 空消息
echo "--- Test 5: 错误处理 ---"
RESP=$(curl -s -o /dev/null -w "%{http_code}" -X POST "$BASE_URL/chat" \
    -H "Content-Type: application/json" \
    -d '{}')
if [ "$RESP" = "422" ]; then
    green "空消息正确返回 422"
    PASS=$((PASS+1))
else
    red "空消息应返回 422，实际 HTTP $RESP"
    FAIL=$((FAIL+1))
fi
echo ""

# 汇总
echo "========================================="
echo "  结果: $PASS 通过 / $FAIL 失败"
echo "========================================="

if [ $FAIL -gt 0 ]; then
    exit 1
fi
