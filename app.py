# -*- coding: utf-8 -*-
"""
EduBrain AI - 智能题库系统
基于 OpenAI API 的智能题库服务，提供兼容 OCS 接口的智能答题功能
作者：Lynn
版本：1.1.0
"""
from flask import Flask, request, jsonify, render_template
from flask_cors import CORS
import re
import time
import logging
import openai
from urllib.parse import urlsplit
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge
from datetime import datetime

from config import Config
from image_questions import (
    image_cache_key, image_prompt, images_from_request, map_choices, option_text,
)
from utils import SimpleCache, format_answer_for_ocs, parse_question_and_options, extract_answer

# 配置日志
logging.basicConfig(
    level=getattr(logging, Config.LOG_LEVEL),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('ai_answer_service')

# 初始化应用
app = Flask(__name__)
CORS(app)  # 启用CORS支持
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
# 默认访问日志包含 GET 查询串，可能带有题干和访问令牌。
logging.getLogger("werkzeug").setLevel(logging.WARNING)

# 初始化缓存
cache = SimpleCache(Config.CACHE_EXPIRATION) if Config.ENABLE_CACHE else None

# 验证OpenAI API密钥
if not Config.OPENAI_API_KEY:
    logger.critical("未设置OpenAI API密钥，请在.env文件中配置OPENAI_API_KEY")
    raise ValueError("请设置环境变量OPENAI_API_KEY")

# 初始化OpenAI客户端
client = openai.OpenAI(
    api_key=Config.OPENAI_API_KEY,
    base_url=Config.OPENAI_API_BASE
)

# 问答记录存储（实际应用中可以使用数据库）
qa_records = []
MAX_RECORDS = 100  # 最多保存100条记录
start_time = time.time()

def verify_access_token(request):
    """验证访问令牌（如果配置了的话）"""
    if Config.ACCESS_TOKEN:
        token = request.headers.get('X-Access-Token') or request.args.get('token')
        if not token or token != Config.ACCESS_TOKEN:
            return False
    return True

def request_answer(prompt, has_images, mapped):
    """仅对空答案或截断结果追加一次有预算上限的调用。"""
    instructions = (
        "请先准确转录题干与各选项中的图文，注意上下标、括号、符号和末尾因子，"
        "独立计算并逐项核对完整表达式。图片编号仅标示图片，不代表选项。"
        if has_images else ""
    )
    instructions += (
        "只返回选项字母，多选用#分隔。"
        if mapped else
        "请直接回答答案，不要解释。选择题只回答选项内容，多选用#分隔。"
        "判断题只回答正确或错误，填空题直接给出答案，多个空用#分隔。"
    )
    model = Config.OPENAI_MODEL
    reasoning = model.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))
    parameter = Config.TOKEN_PARAMETER
    if parameter == "auto":
        official = urlsplit(Config.OPENAI_API_BASE).hostname == "api.openai.com"
        parameter = "max_completion_tokens" if reasoning or (official and has_images) else "max_tokens"
    messages = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": prompt},
    ]
    budget = Config.IMAGE_MAX_TOKENS if has_images else Config.MAX_TOKENS
    limits = [budget]
    if Config.RETRY_MAX_TOKENS > budget:
        limits.append(min(2 * budget, Config.RETRY_MAX_TOKENS))
    for limit in limits:
        response = client.chat.completions.create(
            model=model,
            temperature=1 if reasoning else Config.TEMPERATURE,
            messages=messages,
            **{parameter: limit}
        )
        choice = response.choices[0]
        finish = getattr(choice, "finish_reason", None)
        if getattr(choice.message, "refusal", None) or finish not in (None, "stop", "length"):
            return None
        answer = (choice.message.content or "").strip()
        if answer and finish != "length":
            return answer
    return None


def cacheable_image_answer(answer, question_type, mapping):
    """仅保留已匹配的简短选项和判断，不保存链接、凭证或任意模型文本。"""
    if question_type == "judgement":
        return answer.lower() in {"正确", "错误", "对", "错", "true", "false", "√", "×"}
    if not mapping or question_type not in ("single", "multiple"):
        return False
    return all(re.fullmatch(r"[A-Z]|[一-鿿]{1,12}", item) for item in answer.split("#"))


@app.route('/api/search', methods=['GET', 'POST'])
def search():
    """支持原有文本请求及内嵌图片的 OCS 图文请求。"""
    if not verify_access_token(request):
        return jsonify(code=0, msg="无效的访问令牌"), 403

    try:
        data = request.args if request.method == "GET" else (
            request.get_json() if request.is_json else request.form
        )
        if not isinstance(data, dict):
            return jsonify(code=0, msg="请求格式无效")
        images = images_from_request(data)
        question = data.get("title", "")
        question_type = data.get("type", "")
        options = option_text(data.get("options", ""))
        title = data.get("suggestion_title") or question
        labels = option_text(data.get("suggestion_options") or options)
        if not all(isinstance(x, str) for x in (question, question_type, title)):
            return jsonify(code=0, msg="题干或题型格式无效")
        if not images:
            title, labels = question or title, options or labels
        if not title.strip():
            if not images:
                return jsonify(code=0, msg="未提供问题内容")
            title = "请根据图片作答"
        question = question or title
    except RequestEntityTooLarge:
        return jsonify(code=0, msg="请求过大"), 413
    except (BadRequest, ValueError):
        return jsonify(code=0, msg="请求格式或图片数据无效")

    try:
        use_cache = Config.ENABLE_CACHE and cache is not None and (
            not images or Config.ENABLE_IMAGE_CACHE
        )
        key = (title, question_type, labels)
        if use_cache:
            if images:
                key = (image_cache_key(title, labels, question_type, images, options, Config.OPENAI_MODEL),)
            cached_answer = cache.get(*key)
            if cached_answer:
                return jsonify(format_answer_for_ocs(question, cached_answer))

        mapping = []
        if images:
            prompt, mapping = image_prompt(title, labels, question_type, images, options)
        else:
            prompt = parse_question_and_options(title, labels, question_type)
        ai_answer = request_answer(prompt, bool(images), bool(mapping))
        if not ai_answer:
            return jsonify(code=0, msg="模型没有返回完整答案")
        answer = (
            map_choices(ai_answer, mapping, question_type)
            if mapping else extract_answer(ai_answer, question_type)
        )
        if not answer.strip(" #\t\r\n"):
            return jsonify(code=0, msg="未获得有效答案")
        if use_cache and (not images or cacheable_image_answer(answer, question_type, mapping)):
            cache.set(key[0], answer, *key[1:])

        # 保留普通文本题面板记录，跳过图片题及含临时链接或凭据的文本。
        if not images and not any(
            re.search(r"(?i)https?://|data:image/|sk-[a-z0-9_-]+|(?:token|api[_-]?key)\s*[:=]", field)
            for field in (question, question_type, options, answer)
        ):
            now = datetime.now()
            qa_records.append({
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "timestamp": now.isoformat(),
                "question": question,
                "type": question_type,
                "options": options,
                "answer": answer,
            })
            if len(qa_records) > MAX_RECORDS:
                qa_records.pop(0)
        return jsonify(format_answer_for_ocs(question, answer))
    except ValueError:
        return jsonify(code=0, msg="图片或选项格式无效")
    except Exception as exc:
        logger.error("答题请求失败: %s", type(exc).__name__)
        return jsonify(code=0, msg="答题请求失败，请检查模型和服务配置")


@app.route('/api/health', methods=['GET'])
def health_check():
    """健康检查接口"""
    return jsonify({
        'status': 'ok',
        'message': 'AI题库服务运行正常',
        'version': '1.0.0',
        'cache_enabled': Config.ENABLE_CACHE,
        'model': Config.OPENAI_MODEL
    })

@app.route('/api/cache/clear', methods=['POST'])
def clear_cache():
    """清除缓存接口"""
    # 验证访问令牌
    if not verify_access_token(request):
        return jsonify({
            'success': False,
            'message': '无效的访问令牌'
        }), 403
    
    if not Config.ENABLE_CACHE:
        return jsonify({
            'success': False,
            'message': '缓存未启用'
        })
    
    cache.clear()
    return jsonify({
        'success': True,
        'message': '缓存已清除'
    })

@app.route('/api/stats', methods=['GET'])
def get_stats():
    """获取服务统计信息"""
    # 验证访问令牌
    if not verify_access_token(request):
        return jsonify({
            'success': False,
            'message': '无效的访问令牌'
        }), 403
    
    stats = {
        'version': '1.0.0',
        'uptime': time.time() - start_time,
        'model': Config.OPENAI_MODEL,
        'cache_enabled': Config.ENABLE_CACHE,
        'cache_size': len(cache.cache) if Config.ENABLE_CACHE else 0,
        'qa_records_count': len(qa_records)
    }
    
    return jsonify(stats)

@app.route('/dashboard', methods=['GET'])
def dashboard():
    """仪表盘 - 显示问答记录和系统状态"""
    uptime_seconds = time.time() - start_time
    days = int(uptime_seconds // 86400)
    hours = int((uptime_seconds % 86400) // 3600)
    minutes = int((uptime_seconds % 3600) // 60)
    uptime_str = f"{days}天{hours}小时{minutes}分钟"
    
    return render_template(
        'dashboard.html',
        version="1.1.0",
        cache_enabled=Config.ENABLE_CACHE,
        cache_size=len(cache.cache) if Config.ENABLE_CACHE else 0,
        model=Config.OPENAI_MODEL,
        uptime=uptime_str,
        records=qa_records
    )

@app.route('/', methods=['GET'])
def index():
    """首页 - 显示Web界面"""
    return render_template('index.html')

@app.route('/docs', methods=['GET'])
def docs():
    """API文档页面"""
    with open('api_docs.md', 'r', encoding='utf-8') as f:
        content = f.read()
    
    # 使用markdown库将文档转换为HTML（需要安装：pip install markdown）
    try:
        import markdown
        html_content = markdown.markdown(content, extensions=['tables'])
        
        return f"""
        <html>
            <head>
                <title>AI题库服务 - API文档</title>
                <style>
                    body {{ font-family: Arial, sans-serif; margin: 40px; line-height: 1.6; }}
                    h1, h2, h3 {{ color: #2c3e50; }}
                    .container {{ max-width: 800px; margin: 0 auto; }}
                    code {{ background: #e0e0e0; padding: 2px 4px; border-radius: 3px; }}
                    pre {{ background: #f4f4f4; padding: 10px; border-radius: 4px; overflow-x: auto; }}
                    table {{ border-collapse: collapse; width: 100%; }}
                    th, td {{ border: 1px solid #ddd; padding: 8px; }}
                    th {{ background-color: #f4f4f4; }}
                </style>
            </head>
            <body>
                <div class="container">
                    {html_content}
                </div>
            </body>
        </html>
        """
    except ImportError:
        # 如果没有安装markdown库，则返回纯文本
        return f"""
        <html>
            <head>
                <title>AI题库服务 - API文档</title>
                <style>
                    body {{ font-family: Arial, sans-serif; margin: 40px; line-height: 1.6; }}
                    h1 {{ color: #333; }}
                    .container {{ max-width: 800px; margin: 0 auto; }}
                    pre {{ background: #f4f4f4; padding: 10px; border-radius: 4px; overflow-x: auto; }}
                </style>
            </head>
            <body>
                <div class="container">
                    <h1>AI题库服务 - API文档</h1>
                    <pre>{content}</pre>
                </div>
            </body>
        </html>
        """

if __name__ == '__main__':
    # 开启应用
    app.run(host=Config.HOST, port=Config.PORT, debug=Config.DEBUG)