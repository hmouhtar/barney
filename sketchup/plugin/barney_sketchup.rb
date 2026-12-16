# SketchUp loads this file from its Plugins folder at startup. It loads the
# bridge from Barney's source folder, so a "reload" request picks up edits.
# sketchup/install.sh copies this file into place and fills in the path.
# Load errors go to /tmp/barney-sketchup-loader.log.
BARNEY_SKETCHUP_SERVER = '__SERVER_PATH__'
begin
  load BARNEY_SKETCHUP_SERVER
  Barney::SketchUpBridge.start
rescue Exception => e # rubocop:disable Lint/RescueException -- report LoadError and SyntaxError too
  File.open('/tmp/barney-sketchup-loader.log', 'a') do |f|
    f.puts "#{Time.now} #{e.class}: #{e.message}", *(e.backtrace || []).first(10)
  end
  puts "[Barney bridge] #{e.class}: #{e.message}"
end
