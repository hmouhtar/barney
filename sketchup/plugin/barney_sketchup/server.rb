# Barney's SketchUp bridge, the part that runs inside SketchUp on the Mac.
#
# It listens on 127.0.0.1 only. Barney's container reaches it through
# host.docker.internal, which Docker Desktop forwards to the Mac's loopback.
# Every request must carry the token from workspace/.sketchup/token, because
# the "eval" operation runs any Ruby code in SketchUp.
#
# Protocol: one JSON object per connection, terminated by a newline. The reply
# is one JSON object and a newline. Requests are handled on SketchUp's main
# thread from a UI timer, so the Ruby API is safe to use.
#
# Edits apply without a SketchUp restart: send the "reload" operation.

require 'socket'
require 'json'
require 'stringio'
require 'base64'
require 'tmpdir'

module Barney
  module SketchUpBridge
    VERSION = '1.0.0'
    FILE = File.expand_path(__FILE__)
    ROOT = File.expand_path('../../..', __dir__)
    TOKEN_FILE = File.join(ROOT, 'workspace', '.sketchup', 'token')
    LOG_FILE = File.join(ROOT, 'workspace', '.sketchup', 'bridge.log')
    PORT = (ENV['BARNEY_SKETCHUP_PORT'] || 9878).to_i
    MAX_REQUEST = 32 * 1024 * 1024
    MAX_TEXT = 200_000
    READ_SECONDS = 15

    class << self
      def start
        return if @server
        @server = TCPServer.new('127.0.0.1', PORT)
        @timer = UI.start_timer(0.1, true) { tick }
        log("listening on 127.0.0.1:#{PORT} (bridge #{VERSION}, SketchUp #{Sketchup.version})")
      rescue StandardError => e
        @server = nil
        log("could not start: #{e.class}: #{e.message}")
      end

      def stop
        UI.stop_timer(@timer) if @timer
        @server&.close
      rescue StandardError
        nil
      ensure
        @timer = nil
        @server = nil
      end

      def running?
        !@server.nil?
      end

      def log(message)
        line = "#{Time.now.strftime('%F %T')} #{message}"
        puts "[Barney bridge] #{message}"
        File.open(LOG_FILE, 'a') { |f| f.puts(line) } if File.directory?(File.dirname(LOG_FILE))
      rescue StandardError
        nil
      end

      private

      # A nested event loop, for example a messagebox opened by eval code,
      # fires the timer again. @busy keeps requests strictly one at a time.
      def tick
        return if @busy || @server.nil?
        @busy = true
        5.times do
          client = @server.accept_nonblock(exception: false)
          break if client == :wait_readable || client.nil?
          serve(client)
        end
      rescue StandardError => e
        log("tick failed: #{e.class}: #{e.message}")
      ensure
        @busy = false
      end

      def serve(client)
        line = read_line(client)
        reply = begin
          handle(JSON.parse(line))
        rescue JSON::ParserError => e
          { ok: false, error: { class: 'BadRequest', message: "Invalid JSON: #{e.message}" } }
        end
        client.write(JSON.generate(reply) + "\n")
      rescue StandardError => e
        log("request failed: #{e.class}: #{e.message}")
      ensure
        client.close rescue nil
      end

      def read_line(client)
        data = +''
        deadline = Time.now + READ_SECONDS
        until data.include?("\n")
          left = deadline - Time.now
          raise 'request timed out' if left <= 0 || IO.select([client], nil, nil, left).nil?
          chunk = client.read_nonblock(1 << 20, exception: false)
          next if chunk == :wait_readable
          break if chunk.nil?
          data << chunk
          raise 'request too large' if data.bytesize > MAX_REQUEST
        end
        data
      end

      def handle(request)
        return failure('Unauthorized', 'Bad or missing token.') unless authorized?(request['token'])
        case request['op']
        when 'ping' then { ok: true, bridge: VERSION, sketchup: Sketchup.version, pid: Process.pid }
        when 'info' then { ok: true, info: info }
        when 'eval' then run_eval(request)
        when 'screenshot' then screenshot(request)
        when 'reload' then reload
        else failure('BadRequest', "Unknown op #{request['op'].inspect}.")
        end
      end

      def authorized?(token)
        expected = File.file?(TOKEN_FILE) ? File.read(TOKEN_FILE).strip : ''
        return false if expected.empty? || !token.is_a?(String) || token.bytesize != expected.bytesize
        token.bytes.zip(expected.bytes).reduce(0) { |acc, (a, b)| acc | (a ^ b) }.zero?
      end

      def failure(klass, message, backtrace = nil)
        error = { class: klass, message: message }
        error[:backtrace] = backtrace if backtrace
        { ok: false, error: error }
      end

      def clip(text)
        text.length > MAX_TEXT ? text[0, MAX_TEXT] + "\n[truncated #{text.length - MAX_TEXT} characters]" : text
      end

      # Local variables persist between eval calls, like in a Ruby console.
      def eval_binding
        @eval_binding ||= Object.new.instance_eval { binding }
      end

      def run_eval(request)
        code = request['code'].to_s
        model = Sketchup.active_model
        operation = request.fetch('operation', true) && model
        name = request['undo_name'].to_s.empty? ? 'Barney' : request['undo_name'].to_s
        out = StringIO.new
        saved_out, saved_err = $stdout, $stderr
        $stdout = $stderr = out
        started = Time.now
        model.start_operation(name, true) if operation
        begin
          value = eval(code, eval_binding, request['filename'] || '(barney)', 1)
          model.commit_operation if operation
          { ok: true, result: clip(value.inspect), stdout: clip(out.string), seconds: (Time.now - started).round(3) }
        rescue Exception => e # rubocop:disable Lint/RescueException -- SyntaxError and ScriptError too
          model.abort_operation if operation rescue nil
          trace = (e.backtrace || []).reject { |frame| frame.start_with?(FILE) }
          failure(e.class.name, e.message, trace.first(20))
            .merge(stdout: clip(out.string), seconds: (Time.now - started).round(3), undone: operation ? true : false)
        ensure
          $stdout, $stderr = saved_out, saved_err
        end
      end

      def screenshot(request)
        view = Sketchup.active_model.active_view
        width = (request['width'] || view.vpwidth).to_i.clamp(64, 8000)
        height = (request['height'] || view.vpheight).to_i.clamp(64, 8000)
        view.zoom_extents if request['zoom_extents']
        path = File.join(Dir.tmpdir, "barney-sketchup-#{Process.pid}-#{Time.now.to_f}.png")
        ok = view.write_image(filename: path, width: width, height: height, antialias: true, transparent: false)
        return failure('ScreenshotFailed', 'view.write_image returned false.') unless ok && File.file?(path)
        { ok: true, width: width, height: height, png: Base64.strict_encode64(File.binread(path)) }
      ensure
        File.delete(path) if path && File.exist?(path)
      end

      def info
        model = Sketchup.active_model
        entities = model.entities
        count = ->(type) { entities.count { |e| e.is_a?(type) } }
        {
          title: model.title,
          path: model.path,
          modified: model.modified?,
          sketchup: Sketchup.version,
          units: model.options['UnitsOptions']['LengthUnit'],
          top_level: {
            entities: entities.size,
            groups: count.call(Sketchup::Group),
            components: count.call(Sketchup::ComponentInstance),
            faces: count.call(Sketchup::Face),
            edges: count.call(Sketchup::Edge)
          },
          definitions: model.definitions.size,
          materials: model.materials.size,
          tags: model.layers.map(&:name),
          scenes: model.pages.map(&:name),
          selected: model.selection.size,
          active_path: (model.active_path || []).map { |e| e.respond_to?(:name) ? e.name : e.typename },
          bounds_inches: bounds(model.bounds),
          vray: defined?(VRay) ? true : false,
          extensions: Sketchup.extensions.select(&:loaded?).map(&:name)
        }
      end

      def bounds(box)
        return nil if box.empty?
        { min: box.min.to_a.map { |v| v.to_f.round(3) }, max: box.max.to_a.map { |v| v.to_f.round(3) } }
      end

      def reload
        UI.start_timer(0, false) do
          stop
          load FILE
          start
        end
        { ok: true, reloading: FILE }
      end
    end
  end
end
